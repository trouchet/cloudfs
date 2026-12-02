"""``python -m benchmarks.datasets generate --profile <name> --out <dir> [--seed N] [--profiles file.toml]``."""

import argparse
import sys

from benchmarks.datasets import manifest, profiles


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m benchmarks.datasets", description="Benchmark datasets.")
    commands = parser.add_subparsers(dest="command", required=True)
    gen = commands.add_parser("generate", help="generate a dataset profile and its manifest")
    gen.add_argument("--profile", required=True, help="smoke, standard or stress (see profiles.toml)")
    gen.add_argument("--out", required=True, help="output directory (must be empty or absent)")
    gen.add_argument("--seed", type=int, help="dataset seed (default: [defaults].seed of the profiles file)")
    gen.add_argument("--profiles", help="profiles TOML file (default: the bundled profiles.toml)")
    args = parser.parse_args(argv)
    try:
        m = profiles.generate(args.profile, args.out, args.seed, args.profiles)
    except (profiles.ProfileError, FileExistsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    manifest.validate(args.out, m)
    print(f"{m['id']}: {m['file_count']} files, {m['total_bytes']} bytes in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
