"""Run the checkout with isolated data but the installed Windows tray identity."""

import argparse
import contextlib
import subprocess
import tempfile

import cc_update


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-root", help=(
        "Existing, separate APPDATA root to keep between runs. "
        "Defaults to a temporary profile removed on exit."))
    args = parser.parse_args(argv)
    profile = (contextlib.nullcontext(args.profile_root) if args.profile_root else
               tempfile.TemporaryDirectory(prefix="CCTranslate-Preview-"))
    with profile as root:
        try:
            host, env = cc_update.preview_launch(root)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        return subprocess.call([host, "-B", cc_update.SCRIPT_PATH],
                               cwd=cc_update.APP_DIR, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
