#!/usr/bin/env python3
"""Decrypt Bambu Lab network-plugin and Bambu Studio encrypted log files.

Supports two formats automatically:
  1. Network plugin logs (`debug_network_*.log.enc`):
     AES-128-ECB (no padding; records are NUL-padded to 16-byte boundaries)
     with the compile-time key documented in Doridian/OpenBambuAPI
     `client-plugin-internals.md` (`yyuBcftO2jkZeucy`).
     Records contain Unit-Separator (0x1f) delimited spdlog format IDs + args.

  2. Bambu Studio logs (`studio_*_enc*.log.*`):
     Plaintext `BEGIN_HEADER\\n{...}\\nEND_HEADER\\n` followed by a chained
     AES-256-CBC ciphertext stream (`LogSink.cpp` in BambuStudio).
     When `enc_key_type == "local"`, uses the built-in US/CN default key+IV
     matched by `enc_key_tag`. Cloud-fetched keys require `--key` and `--iv`.

Uses `cryptography` if available, falling back to `openssl enc` CLI.
Output files are created with mode 0600 because logs may contain sensitive data.

Usage:
  decrypt_plugin_log.py <input> [-o <output>] [--raw] [--key STR] [--iv STR]
  decrypt_plugin_log.py <input1> <input2> ... --out-dir <dir>
"""

import argparse
import json
import os
import subprocess
import sys

# Network plugin AES-128-ECB key (Doridian/OpenBambuAPI client-plugin-internals.md)
PLUGIN_ECB_KEY = b"yyuBcftO2jkZeucy"

# BambuStudio LogSink.cpp built-in local AES-256-CBC keys
STUDIO_LOCAL_KEYS = {
    "7f79c976547b46fa4e1293f78b0e94541761106519": (
        b"tzLvjYZy8QDFqVOirPxDxEDF0yFENgl0",
        b"YGUgmQ9mCs5N3yqJ",
    ),  # US / dc default
    "68ba6f1721a2a225e9a499c1f73678931761106584": (
        b"OruMpXAHc7K8cgqLbJnRbAPOcQmFnH3J",
        b"Ln2XZ0u6SLGfhftc",
    ),  # CN default
}

HEADER_BEGIN = b"BEGIN_HEADER\n"
HEADER_END = b"\nEND_HEADER\n"


def _decrypt_aes(mode: str, key: bytes, iv: bytes | None, data: bytes) -> bytes:
    """Decrypt block-aligned ciphertext with AES-128-ECB or AES-256-CBC (nopad)."""
    aligned = len(data) - (len(data) % 16)
    ct = data[:aligned]
    if not ct:
        return b""

    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        if mode == "aes-128-ecb":
            cipher = Cipher(algorithms.AES(key), modes.ECB())
        elif mode == "aes-256-cbc":
            assert iv is not None
            cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        else:
            raise ValueError(f"unsupported mode: {mode}")
        dec = cipher.decryptor()
        return dec.update(ct) + dec.finalize()
    except ImportError:
        pass

    cmd = ["openssl", "enc", "-d", f"-{mode}", "-nopad", "-K", key.hex()]
    if iv is not None:
        cmd += ["-iv", iv.hex()]
    proc = subprocess.run(cmd, input=ct, capture_output=True, check=True)
    return proc.stdout


def format_plugin_stream(raw: bytes) -> str:
    """Clean NUL padding and 0x1f-delimited spdlog format-ID records."""
    cleaned = raw.replace(b"\x00", b"").decode("utf-8", errors="replace")
    out_lines = []
    for line in cleaned.splitlines():
        if "\x1f" in line:
            prefix, rest = line.split("\x1f", 1)
            parts = rest.split("\x1f")
            # Drop trailing empty element produced by terminating 0x1f
            if parts and parts[-1] == "":
                parts = parts[:-1]
            if parts:
                fmt_id = parts[0]
                args = parts[1:]
                if args:
                    out_lines.append(f"{prefix}[#{fmt_id}] " + " | ".join(args))
                else:
                    out_lines.append(f"{prefix}[#{fmt_id}]")
            else:
                out_lines.append(prefix)
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if out_lines else "")


def decrypt_bytes(
    data: bytes,
    raw_output: bool = False,
    key_override: bytes | None = None,
    iv_override: bytes | None = None,
) -> tuple[str, bytes]:
    """Auto-detect log format and return (format_label, decrypted_bytes)."""
    if data.startswith(HEADER_BEGIN):
        end_idx = data.find(HEADER_END, len(HEADER_BEGIN))
        if end_idx == -1:
            raise ValueError("Found BEGIN_HEADER without END_HEADER")
        hdr_bytes = data[len(HEADER_BEGIN) : end_idx]
        hdr = json.loads(hdr_bytes.decode("utf-8"))
        tag = hdr.get("enc_key_tag", "")
        key_type = hdr.get("enc_key_type", "")
        if key_override and iv_override:
            key, iv = key_override, iv_override
        elif tag in STUDIO_LOCAL_KEYS:
            key, iv = STUDIO_LOCAL_KEYS[tag]
        else:
            raise ValueError(
                f"Studio log uses non-local key (enc_key_type={key_type!r}, "
                f"enc_key_tag={tag!r}); pass --key and --iv"
            )
        ct = data[end_idx + len(HEADER_END) :]
        plain = _decrypt_aes("aes-256-cbc", key, iv, ct)
        if raw_output:
            return ("studio_aes256_cbc", plain)
        cleaned = plain.replace(b"\x00", b"")
        return ("studio_aes256_cbc", cleaned)

    key = key_override or PLUGIN_ECB_KEY
    plain = _decrypt_aes("aes-128-ecb", key, None, data)
    if raw_output:
        return ("plugin_aes128_ecb", plain)
    return ("plugin_aes128_ecb", format_plugin_stream(plain).encode("utf-8"))


def write_private(path: str, content: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(content)
    except Exception:
        os.close(fd)
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="Encrypted log file(s)")
    ap.add_argument("-o", "--output", help="Output file (single-input mode; chmod 600)")
    ap.add_argument("--out-dir", help="Output directory (multi-input mode; files chmod 600)")
    ap.add_argument("--raw", action="store_true", help="Keep raw decrypted bytes without formatting")
    ap.add_argument("--key", help="Override ASCII decryption key")
    ap.add_argument("--iv", help="Override ASCII IV (for AES-256-CBC)")
    args = ap.parse_args()

    if args.output and len(args.inputs) > 1:
        ap.error("-o/--output can only be used with a single input file; use --out-dir")

    key_ov = args.key.encode("utf-8") if args.key else None
    iv_ov = args.iv.encode("utf-8") if args.iv else None

    for inp in args.inputs:
        with open(inp, "rb") as f:
            data = f.read()
        fmt, out = decrypt_bytes(data, raw_output=args.raw, key_override=key_ov, iv_override=iv_ov)
        if args.output:
            write_private(args.output, out)
            print(f"{inp} -> {args.output} ({fmt}, {len(out)} bytes)", file=sys.stderr)
        elif args.out_dir:
            os.makedirs(args.out_dir, mode=0o700, exist_ok=True)
            out_path = os.path.join(args.out_dir, os.path.basename(inp) + ".txt")
            write_private(out_path, out)
            print(f"{inp} -> {out_path} ({fmt}, {len(out)} bytes)", file=sys.stderr)
        else:
            sys.stdout.buffer.write(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
