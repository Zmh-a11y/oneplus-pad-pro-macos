#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""审计、打包、校验或下载板级预构建发布。"""

import argparse
from pathlib import Path
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer import prebuilt


def _safe_text(text: str, stream) -> str:
    enc = getattr(stream, "encoding", None)
    if not isinstance(enc, str) or not enc:
        enc = "ascii"
    return text.encode(enc, errors="replace").decode(enc, errors="replace")


def _safe_print(message: str, *, file=None, flush: bool = False) -> None:
    stream = sys.stdout if file is None else file
    try:
        print(message, file=stream, flush=flush)
    except UnicodeEncodeError:
        print(_safe_text(message, stream), file=stream, flush=flush)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    audit = commands.add_parser("audit", help="审计目录或归档")
    audit.add_argument("path", type=Path)
    audit.add_argument("--kind", choices=prebuilt.ARCHIVE_NAMES)
    pack = commands.add_parser("pack", help="从暂存目录打包")
    for kind in prebuilt.ARCHIVE_NAMES:
        pack.add_argument("--" + kind.replace("_", "-"), type=Path)
    pack.add_argument("--installer-img", type=Path)
    pack.add_argument("--output-dir", type=Path, required=True)
    pack.add_argument("--version")
    pack.add_argument("--signing-key", type=Path, help="Ed25519 私钥 PEM 路径（可选，用于生成 prebuilt-manifest.sig）")
    pack.add_argument("--key-id", default="default", help="Ed25519 签名 key_id")
    verify = commands.add_parser("verify", help="校验发布目录")
    verify.add_argument("release_dir", type=Path)
    verify.add_argument("--public-key", action="append", type=Path, dest="public_keys",
                        help="受信 Ed25519 公钥 PEM 路径（可重复指定）")
    verify.add_argument("--require-signature", action="store_true",
                        help="强制要求并验证 prebuilt-manifest.sig")
    download = commands.add_parser("download", help="下载并校验发布文件")
    download.add_argument("--cache-dir", type=Path, required=True)
    download.add_argument("--release-base", default=prebuilt.DEFAULT_RELEASE_BASE)
    download.add_argument("--proxy")
    download.add_argument("--version")
    download.add_argument("--asset", action="append", dest="assets")
    download.add_argument("--public-key", action="append", type=Path, dest="public_keys",
                        help="受信 Ed25519 公钥 PEM 路径（可重复指定）")
    download.add_argument("--require-signature", action="store_true",
                        help="强制要求并验证 prebuilt-manifest.sig")
    args = parser.parse_args(argv)
    try:
        if args.action == "audit":
            check = prebuilt.audit_prebuilt_tree if args.path.is_dir() else prebuilt.audit_prebuilt_archive
            check(args.path, kind=args.kind)
        elif args.action == "pack":
            stages = {k: getattr(args, k) for k in prebuilt.ARCHIVE_NAMES if getattr(args, k)}
            prebuilt.pack_release(stages, args.output_dir, version=args.version,
                                  installer_img=args.installer_img,
                                  signing_key_pem=args.signing_key, key_id=args.key_id)
        elif args.action == "verify":
            prebuilt.verify_release_dir(args.release_dir,
                                        public_keys=args.public_keys or None,
                                        require_signature=args.require_signature)
        else:
            prebuilt.download_release(args.cache_dir, version=args.version, release_base=args.release_base,
                                      assets=args.assets, proxy=args.proxy,
                                      public_keys=args.public_keys or None,
                                      require_signature=args.require_signature)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as error:
        try:
            parser.error(str(error))
        except UnicodeEncodeError:
            try:
                parser.error(_safe_text(str(error), sys.stderr))
            except UnicodeEncodeError:
                _safe_print(f"error: {error}", file=sys.stderr)
                raise SystemExit(2)
    _safe_print("完成")


if __name__ == "__main__":
    main()
