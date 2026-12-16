"""Read a bounded slice or hash one source file. Never invoke a shell."""

from common import *


def main():
    p = parser()
    p.add_argument("command", choices=["head", "sha256"])
    p.add_argument("relative")
    a = p.parse_args()
    i = inventory(a.work)
    path = readable(safe_boundary(Path(i["input"]), a.relative))
    h = sha(path)
    require(i["files"].get(a.relative) == h, "source drift")
    out = h if a.command == "sha256" else decode(path.read_bytes()[:1500])[0][:480]
    trace(a.work, "read", h, out)
    print(out)


if __name__ == "__main__":
    run(main)
