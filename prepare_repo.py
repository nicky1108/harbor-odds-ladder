"""Fill the two repository-specific badges offline after a GitHub name is known."""

import argparse
import json
import re

from bot.config import ROOT, SLUG

BADGE = f"https://make.fun/badge/{SLUG}"
BOUNTY = f"https://make.fun/bounty/{SLUG}"
BEGIN = "<!-- competition badges -->"
END = "<!-- end badges -->"


def set_badges(text, repo):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}", repo):
        raise ValueError("expected GitHub owner/repository")
    if repo.split("/")[1] in (".", ".."):
        raise ValueError("invalid repository name")
    before, old = text.split(BEGIN)
    _, after = old.split(END)
    urls = (("Week 01", BADGE), ("Rank", f"{BADGE}/{repo}/rank"), ("Reward", f"{BADGE}/{repo}/reward"))
    lines = [f"[![{label}]({base}.svg)]({BOUNTY})" for label, base in urls]
    return before + BEGIN + "\n" + "\n".join(lines) + "\n" + END + after


def public_address(wallet):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    if not 32 <= len(wallet) <= 44:
        raise ValueError("expected public address")
    n = 0
    for ch in wallet:
        n = n * 58 + alphabet.index(ch)
    if len(wallet) - len(wallet.lstrip("1")) + (n.bit_length() + 7) // 8 != 32:
        raise ValueError("invalid address length")
    return wallet


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("--public-wallet", help="optional linked public address only")
    args = parser.parse_args()
    readme = ROOT / "README.md"
    text = set_badges(readme.read_text(), args.repository)
    if args.public_wallet:
        owner = ROOT / ".makefun" / "owner.json"
        data = {"wallet": public_address(args.public_wallet)}
        if owner.exists() and json.loads(owner.read_bytes()) != data:
            parser.error("owner already set")
        if not owner.exists():
            owner.parent.mkdir(exist_ok=True)
            with owner.open("x") as out:
                json.dump(data, out)
                out.write("\n")
    readme.write_text(text)


if __name__ == "__main__":
    main()
