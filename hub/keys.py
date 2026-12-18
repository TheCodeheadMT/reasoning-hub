"""Make an app key: python -m hub.keys my-app [--external]. The key is shown once; only its hash is stored."""

import argparse
import hashlib
import secrets

import yaml


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--external", action="store_true", help="allow public requests to external models")
    args = parser.parse_args()
    key = "hub-" + secrets.token_urlsafe(32)
    print(f"Key (save it now): {key}\n\nAdd under apps: in apps.yaml:\n")
    print(yaml.safe_dump([{
        "name": args.name, "key_sha256": hashlib.sha256(key.encode()).hexdigest(), "default_class": "pii",
        "allowed_classes": ["public", "internal", "pii"], "external": args.external}], sort_keys=False))


if __name__ == "__main__":
    main()
