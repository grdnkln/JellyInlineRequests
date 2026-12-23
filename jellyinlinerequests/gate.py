"""Read the Seerr disk gate.

The gate file is written by seerr-gate. Requests are allowed only when the
first line says the gate is open. A missing or unreadable file is closed.
"""


def requests_open(path):
    try:
        with open(path, encoding="utf-8") as handle:
            first = handle.readline().strip()
    except OSError:
        return False
    return first == "# seerr-disk-gate state=open"
