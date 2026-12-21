"""只读查询当前 Orbit 主机的主机名、本机 IP 和可获取的公网出口 IP。"""

import json
import socket
import subprocess
from urllib.request import Request, urlopen


def local_addresses() -> list[str]:
    addresses: set[str] = set()
    try:
        for family, _, _, _, sockaddr in socket.getaddrinfo(socket.gethostname(), None):
            if family in (socket.AF_INET, socket.AF_INET6):
                addresses.add(str(sockaddr[0]).split("%")[0])
    except OSError:
        pass
    try:
        result = subprocess.run(
            ["hostname", "-I"], capture_output=True, text=True, timeout=1, check=False
        )
        if result.returncode == 0:
            addresses.update(result.stdout.split())
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            addresses.add(sock.getsockname()[0])
    except OSError:
        pass
    return sorted(addresses)


def public_ip() -> str | None:
    try:
        request = Request(
            "https://api.ipify.org?format=json",
            headers={"User-Agent": "orbit-host-info/1.0"},
        )
        with urlopen(request, timeout=2) as response:
            payload = json.loads(response.read(4096))
        value = payload.get("ip") if isinstance(payload, dict) else None
        return value if isinstance(value, str) and value else None
    except Exception:
        return None


def main() -> None:
    print(
        json.dumps(
            {
                "hostname": socket.gethostname(),
                "local_ips": local_addresses(),
                "public_ip": public_ip(),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
