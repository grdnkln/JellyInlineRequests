"""Read the Seerr disk gate.

seerr-gate writes this file. The first line is the whole decision:
requests are allowed only when it is exactly
`# seerr-disk-gate state=open`.

A missing, unreadable, or differently worded file is closed. Play then
shows the full-server card and sends nothing to Seerr. The check happens
at Play time, so a gate that closes while a details page is open still
blocks the request.
"""


def requests_open(path):
    try:
        with open(path, encoding="utf-8") as handle:
            first = handle.readline().strip()
    except OSError:
        return False
    return first == "# seerr-disk-gate state=open"
