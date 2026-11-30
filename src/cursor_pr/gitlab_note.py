"""Read one GitLab preference note in an isolated, time-limited child."""
import json
import sys

import httpx

from cursor_pr.gitlab_tls import client_options

NOTE_BYTES = 128 * 1024
NOT_FOUND = 4


def read_note(url, token):
    headers = {"PRIVATE-TOKEN": token, "Accept-Encoding": "identity"}
    with httpx.Client(headers=headers, follow_redirects=False, **client_options()) as client:
        with client.stream("GET", url) as response:
            if response.status_code == 404:
                return None
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("Unsupported encoding for GitLab preference note")
            body = bytearray()
            for chunk in response.iter_raw():
                if len(body) + len(chunk) > NOTE_BYTES:
                    raise ValueError("GitLab preference note response exceeds its size limit")
                body.extend(chunk)
            return body


def main():
    try:
        request = json.load(sys.stdin)
        body = read_note(request["url"], request["token"])
        if body is None:
            return NOT_FOUND
        sys.stdout.buffer.write(body)
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
