// Host Bambu's network plugin (libbambu_networking.so) the way Bambu Studio drives a CLOUD-mode
// printer, so the plugin itself signs and routes commands. Call sequence follows Bambu Studio
// v02.08.04.61 (GUI_App.cpp init + on_user_login_handle + on_printer_connected + DeviceManager's
// 1 Hz refresher). Normally run via bambu.py, not by hand.
//
// usage: cloud_agent <plugin.so> <data_dir> <cert_dir> <dev_id> check
//        cloud_agent <plugin.so> <data_dir> <cert_dir> <dev_id> send '<json>' [more json...]
//        cloud_agent <plugin.so> <data_dir> <cert_dir> <dev_id> sdprint <file.gcode.3mf>
// env:   SLICER_UUID   X-BBL-Device-ID (Studio's app.slicer_uuid)
//        CLIENT_VERSION  X-BBL-Client-Version (default: the plugin's own version)
//        BAMBU_REGION  US (default, all non-China accounts) or CN
//        DST_FILE, RAW  sdprint overrides (see below)
#include <dlfcn.h>
#include <unistd.h>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <csignal>
#include <ctime>
#include <deque>
#include <functional>
#include <map>
#include <mutex>
#include <random>
#include <string>
#include <thread>
#include <vector>

typedef std::function<void(std::string)> StrFn;
typedef std::function<void(int, std::string, std::string)> LocalConnFn;
typedef std::function<void(std::string, std::string)> MsgFn;
typedef std::function<void(std::function<void()>)> QueueFn;
typedef std::function<void(int, int)> ServerConnFn;
typedef std::function<void(unsigned, std::string)> HttpErrFn;
typedef std::function<std::string()> CountryFn;
typedef std::function<void(int, bool)> LoginFn;

// Verbatim layout of BBL::PrintParams from BambuStudio v02.08.04.61 bambu_networking.hpp:229-281
// (passed BY VALUE to bambu_network_start_sdcard_print, so the layout must match exactly).
namespace BBL {
struct PrintParams {
    std::string dev_id, task_name, project_name, preset_name, filename, config_filename;
    int plate_index;
    std::string ftp_folder, ftp_file, ftp_file_md5, nozzle_mapping, ams_mapping, ams_mapping2,
        ams_mapping_info, nozzles_info, connection_type, comments;
    int origin_profile_id = 0;
    int stl_design_id = 0;
    std::string origin_model_id, print_type, dst_file, dev_name;
    std::string dev_ip;
    bool use_ssl_for_ftp;
    bool use_ssl_for_mqtt;
    std::string username, password;
    bool task_bed_leveling, task_flow_cali, task_vibration_cali, task_layer_inspect,
        task_record_timelapse, task_timelapse_use_internal, task_use_ams;
    std::string task_bed_type, extra_options;
    int auto_bed_leveling{0};
    int auto_flow_cali{0};
    int auto_offset_cali{0};
    int extruder_cali_manual_mode{-1};
    bool task_ext_change_assist;
    bool try_emmc_print;
    std::string svc_context, slicer_uid, queue_plate_id;
};
}  // namespace BBL
typedef std::function<void(int, int, std::string)> OnUpdateStatusFn;
typedef std::function<bool()> WasCancelledFn;

static void* H;
template <class T> T sym(const char* n) {
    void* p = dlsym(H, n);
    if (!p) { fprintf(stderr, "missing symbol %s\n", n); _exit(2); }
    return reinterpret_cast<T>(p);
}
#define CALL(type, name, ...) sym<type>("bambu_network_" name)(__VA_ARGS__)

// main-thread queue (Studio runs plugin callbacks via CallAfter on the GUI thread)
static std::mutex qm;
static std::deque<std::function<void()>> q;
static volatile sig_atomic_t g_stop = 0;
static void on_sig(int) { g_stop = 1; }
static void drain() {
    for (;;) {
        std::function<void()> f;
        { std::lock_guard<std::mutex> l(qm); if (q.empty()) return; f = std::move(q.front()); q.pop_front(); }
        try { f(); } catch (...) {}
    }
}
static void pump(int ms) {
    auto end = std::chrono::steady_clock::now() + std::chrono::milliseconds(ms);
    while (!g_stop && std::chrono::steady_clock::now() < end) { drain(); std::this_thread::sleep_for(std::chrono::milliseconds(20)); }
}
template <class P> static bool wait_for(P pred, int ms) {
    auto end = std::chrono::steady_clock::now() + std::chrono::milliseconds(ms);
    while (!g_stop && std::chrono::steady_clock::now() < end) { drain(); if (pred()) return true; std::this_thread::sleep_for(std::chrono::milliseconds(20)); }
    return false;
}
static std::string json_esc(const std::string& s) {
    std::string o; o.reserve(s.size());
    for (char c : s) { if (c == '"' || c == '\\') o.push_back('\\'); o.push_back(c); }
    return o;
}
static int next_seq_id() {
    static std::atomic<int> cur{0};
    int v = cur.fetch_add(1);
    if (v == 0) {
        std::random_device rd;
        int base = 20100 + (int)((rd() ^ (unsigned)getpid() ^ (unsigned)time(nullptr)) % 9800);
        cur.store(base + 1);
        return base;
    }
    return 20100 + ((v - 20100) % 9800);
}
static void out(const char* tag, const std::string& s, size_t max = 400) {
    printf("[%s] %.*s\n", tag, (int)std::min(max, s.size()), s.c_str());
    fflush(stdout);
}

int main(int argc, char** argv) {
    if (argc < 6) { fprintf(stderr, "usage: %s plugin data_dir cert_dir dev_id check|send|sdprint [args...]\n", argv[0]); return 1; }
    std::string plugin = argv[1], data = argv[2], certdir = argv[3], dev = argv[4], mode = argv[5];
    std::vector<std::string> msgs(argv + 6, argv + argc);
    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);
    if (access("/etc/ssl/certs/ca-certificates.crt", R_OK) == 0) {
        setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt", 0);
        setenv("CURL_CA_BUNDLE", "/etc/ssl/certs/ca-certificates.crt", 0);
    }

    H = dlopen(plugin.c_str(), RTLD_NOW | RTLD_LOCAL);
    if (!H) { fprintf(stderr, "dlopen: %s\n", dlerror()); return 2; }
    std::string plugin_ver = sym<std::string (*)()>("bambu_network_get_version")();
    printf("plugin version %s\n", plugin_ver.c_str());
    std::string region = getenv("BAMBU_REGION") ? getenv("BAMBU_REGION") : "US";
    // BBL::PrintParams is passed by value: only start prints with plugin versions whose layout we checked
    bool layout_ok = plugin_ver.rfind("02.08.", 0) == 0 || plugin_ver.rfind("02.09.", 0) == 0;
    if (mode == "sdprint" && !layout_ok && !getenv("FORCE")) {
        fprintf(stderr, "plugin %s: PrintParams layout unverified (tested 02.08-02.09); set FORCE=1 to try\n", plugin_ver.c_str());
        return 10;
    }

    void* a = CALL(void* (*)(std::string), "create_agent", data);
    CALL(void (*)(void*, bool), "enable_multi_machine", a, false);
    CALL(int (*)(void*, std::string), "set_config_dir", a, data);
    CALL(int (*)(void*), "init_log", a);
    CALL(int (*)(void*, std::string, std::string), "set_cert_file", a, certdir, "slicer_base64.cer");
    std::map<std::string, std::string> hdr{{"X-BBL-Client-Type", "slicer"}, {"X-BBL-Client-Name", "BambuStudio"},
        {"X-BBL-Client-Version", getenv("CLIENT_VERSION") ? getenv("CLIENT_VERSION") : plugin_ver},
        {"X-BBL-OS-Type", "linux"}, {"X-BBL-OS-Version", "6.0.0"}, {"X-BBL-Language", "en"}};
    if (getenv("SLICER_UUID")) hdr["X-BBL-Device-ID"] = getenv("SLICER_UUID");
    CALL(int (*)(void*, std::map<std::string, std::string>), "set_extra_http_header", a, hdr);

    std::atomic<int> server_rc{-999};
    std::atomic<bool> printer_up{false}, cert_ok{false}, got_push{false}, cmd_err{false};
    std::atomic<bool> print_done{false};
    std::atomic<int> print_stage{-1}, print_code{0};
    std::mutex wm;
    std::vector<std::string> watch;  // command names whose replies we print
    CALL(int (*)(void*, QueueFn), "set_queue_on_main_fn", a, [](std::function<void()> f) {
        std::lock_guard<std::mutex> l(qm); q.push_back(std::move(f));
    });
    CALL(int (*)(void*, ServerConnFn), "set_on_server_connected_fn", a, [&server_rc](int rc, int reason) {
        printf("[server_connected] rc=%d reason=%d\n", rc, reason); fflush(stdout); server_rc = rc;
    });
    CALL(int (*)(void*, StrFn), "set_on_printer_connected_fn", a, [&printer_up](std::string t) { out("printer_connected", t); printer_up = true; });
    CALL(int (*)(void*, CountryFn), "set_get_country_code_fn", a, [region]() { return region; });
    CALL(int (*)(void*, StrFn), "set_on_subscribe_failure_fn", a, [](std::string t) { out("subscribe_failure", t); });
    CALL(int (*)(void*, LocalConnFn), "set_on_local_connect_fn", a, [](int st, std::string, std::string m) {
        printf("[local_connect] status=%d %s\n", st, m.c_str()); fflush(stdout);
    });
    CALL(int (*)(void*, HttpErrFn), "set_on_http_error_fn", a, [](unsigned c, std::string b) { printf("[http_error] %u %.200s\n", c, b.c_str()); fflush(stdout); });
    CALL(int (*)(void*, LoginFn), "set_on_user_login_fn", a, [](int online, bool login) { printf("[user_login] online=%d login=%d\n", online, (int)login); fflush(stdout); });
    auto on_msg = [&cert_ok, &got_push, &cmd_err, &wm, &watch](const char* via, const std::string&, const std::string& m) {
        if (m == "device_cert_installed") { cert_ok = true; out(via, "device_cert_installed"); return; }
        if (m.size() < 40) { out(via, m); return; }  // other plugin control signals (wait_info, unsigned_studio...)
        if (m.find("push_status") != std::string::npos) got_push = true;
        bool hit = m.find("err_code") != std::string::npos || m.find("\"result\"") != std::string::npos;
        {
            std::lock_guard<std::mutex> l(wm);
            for (auto& w : watch) if (m.find("\"" + w + "\"") != std::string::npos) hit = true;
        }
        if (hit && m.find("push_status") == std::string::npos) {
            if (m.find("err_code") != std::string::npos && m.find("\"err_code\":0") == std::string::npos) cmd_err = true;
            out(via, m, 1400);
        }
    };
    CALL(int (*)(void*, MsgFn), "set_on_message_fn", a, [on_msg](std::string id, std::string m) { on_msg("cloud_msg", id, m); });
    CALL(int (*)(void*, MsgFn), "set_on_local_message_fn", a, [on_msg](std::string id, std::string m) { on_msg("local_msg", id, m); });
    CALL(int (*)(void*, MsgFn), "set_on_user_message_fn", a, [on_msg](std::string id, std::string m) { on_msg("user_msg", id, m); });

    CALL(int (*)(void*, std::string), "set_country_code", a, region);
    printf("start=%d logged_in=%d\n", CALL(int (*)(void*), "start", a), (int)CALL(bool (*)(void*), "is_user_login", a));
    printf("update_cert=%d\n", CALL(int (*)(void*), "update_cert", a));
    CALL(int (*)(void*, std::function<void(std::string)>), "set_on_ssdp_msg_fn", a, [](std::string) {});
    printf("start_discovery=%d\n", (int)CALL(bool (*)(void*, bool, bool), "start_discovery", a, true, false));
    fflush(stdout);

    int rc = 0;
    auto shutdown = [&]() {
        CALL(int (*)(void*, std::string), "set_user_selected_machine", a, "");
        CALL(bool (*)(void*, bool, bool), "start_discovery", a, false, false);
        pump(500);
        CALL(int (*)(void*), "destroy_agent", a);
        printf("clean shutdown\n"); fflush(stdout);
        _exit(rc);
    };

    printf("connect_server=%d\n", CALL(int (*)(void*), "connect_server", a)); fflush(stdout);
    if (!wait_for([&] { return server_rc != -999; }, 20000) || server_rc < 0) { printf("cloud not connected\n"); rc = 3; shutdown(); }
    CALL(int (*)(void*, std::string), "start_subscribe", a, "app");
    printf("set_user_selected_machine=%d\n", CALL(int (*)(void*, std::string), "set_user_selected_machine", a, dev)); fflush(stdout);
    if (!wait_for([&] { return (bool)printer_up; }, 20000)) { printf("printer never connected\n"); rc = 4; shutdown(); }

    auto send = [a, &dev](const std::string& j, int qos) {
        int r = CALL(int (*)(void*, std::string, std::string, int, int), "send_message", a, dev, j, qos, 0);
        printf("send_message rc=%d  %.90s\n", r, j.c_str()); fflush(stdout);
        return r;
    };
    // fresh ids per run: stock plugins hardcode "20001" for project_file, and reused ids can get 84033544
    send(R"({"pushing":{"sequence_id":")" + std::to_string(next_seq_id()) + R"(","command":"pushall","version":1,"push_target":1}})", 0);
    send(R"({"info":{"sequence_id":")" + std::to_string(next_seq_id()) + R"(","command":"get_version"}})", 1);
    send(R"({"system":{"sequence_id":")" + std::to_string(next_seq_id()) + R"(","command":"get_access_code"}})", 0);
    wait_for([&] { return (bool)got_push; }, 10000);
    printf("push_status received: %d\n", (int)got_push); fflush(stdout);

    for (int i = 0; i < 20 && !cert_ok && !g_stop; i++) {
        CALL(int (*)(void*), "refresh_connection", a);
        CALL(void (*)(void*, std::string, bool), "install_device_cert", a, dev, false);
        pump(1000);
    }
    printf("device_cert_installed: %d\n", (int)cert_ok); fflush(stdout);

    if (mode == "check") rc = cert_ok ? 0 : 8;
    if (mode == "send") {
        for (auto& m : msgs) {
            auto p = m.find("\"command\":\"");
            if (p != std::string::npos) {
                auto end_q = m.find('"', p + 11);
                if (end_q != std::string::npos) { std::lock_guard<std::mutex> l(wm); watch.push_back(m.substr(p + 11, end_q - p - 11)); }
            }
            if (send(m, 1) != 0) rc = 5;
            pump(6000);
        }
    }
    // sdprint <file.gcode.3mf> : start a file that is already on the SD card root, plate 1, AMS slot 0.
    // env DST_FILE overrides the path (default "sdcard/<file>"), RAW=1 sends project_file directly.
    if (mode == "sdprint" && !msgs.empty() && cert_ok) {
        std::string file = msgs[0];
        std::string stem = file.substr(0, file.find(".gcode.3mf") != std::string::npos ? file.find(".gcode.3mf") : file.rfind('.'));
        std::string dst = getenv("DST_FILE") ? getenv("DST_FILE") : "sdcard/" + file;
        { std::lock_guard<std::mutex> l(wm); watch.push_back("project_file"); }
        if (getenv("RAW")) {
            std::string url = (dst.find("://") != std::string::npos)
                ? dst
                : ("file:///" + (!dst.empty() && dst[0] == '/' ? dst.substr(1) : dst));
            std::string j = std::string(R"({"print":{"sequence_id":")") + std::to_string(next_seq_id()) +
                R"(","command":"project_file","param":"Metadata/plate_1.gcode","project_id":"0","profile_id":"0","task_id":"0","subtask_id":"0","subtask_name":")" +
                json_esc(stem) + R"(","file":")" + json_esc(file) + R"(","url":")" + json_esc(url) +
                R"(","md5":"from_sd_card","bed_type":"auto","bed_leveling":true,"flow_cali":false,"vibration_cali":false,"layer_inspect":false,"timelapse":false,"use_ams":true,"ams_mapping":[0],"ams_mapping2":[{"ams_id":0,"slot_id":0}],"auto_bed_leveling":1,"nozzle_offset_cali":0,"cfg":"0","extrude_cali_flag":0}})";
            if (send(j, 1) != 0) rc = 6;
        } else {
            BBL::PrintParams p{};
            p.dev_id = dev; p.project_name = stem; p.task_name = stem; p.plate_index = 1;
            p.print_type = "from_sdcard_view"; p.dst_file = dst; p.ftp_folder = "sdcard/";
            p.connection_type = "cloud";
            p.use_ssl_for_ftp = true; p.use_ssl_for_mqtt = true; p.username = "bblp";
            p.task_bed_leveling = true; p.auto_bed_leveling = 1;
            p.task_use_ams = true; p.ams_mapping = "[0]"; p.ams_mapping2 = R"([{"ams_id":0,"slot_id":0}])";
            p.task_bed_type = "auto"; p.extruder_cali_manual_mode = -1;
            int r = CALL(int (*)(void*, BBL::PrintParams, OnUpdateStatusFn, WasCancelledFn), "start_sdcard_print", a, p,
                [&print_done, &print_stage, &print_code](int status, int code, std::string msg) {
                    printf("[print_status] status=%d code=%d %s\n", status, code, msg.c_str()); fflush(stdout);
                    print_stage = status; print_code = code;
                    if (status >= 6) print_done = true;
                },
                []() { return g_stop != 0; });
            printf("start_sdcard_print rc=%d\n", r); fflush(stdout);
            if (r != 0) rc = 7;
            wait_for([&print_done] { return (bool)print_done; }, 10000);
            if (print_stage == 7 || print_stage == 8) rc = 7;
        }
        pump(4000);
        if (cmd_err && rc == 0) rc = 9;
    } else if (mode == "sdprint") {
        printf("not starting a print: device cert not installed\n");
        rc = 8;
    }
    pump(2000);
    shutdown();
}
