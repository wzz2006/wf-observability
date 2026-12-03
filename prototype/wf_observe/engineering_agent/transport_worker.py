"""Internal helper executable. Only this process receives the model credential."""
import json
import os
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, message, headers, newurl):
        return None


def main():
    limit = 1024 * 1024
    data = sys.stdin.buffer.read(262_145)
    if not data or len(data) > 262_144:
        return 1
    try:
        request = Request("https://api.deepseek.com/chat/completions", data=data, headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"],
        })
        with build_opener(ProxyHandler({}), RejectRedirect()).open(request, timeout=25) as stream:
            output = stream.read(limit + 1)
        if len(output) > limit:
            return 1
        sys.stdout.buffer.write(output)
        return 0
    except HTTPError as error:
        print(json.dumps({"error": f"MODEL_HTTP_{error.code}"}))
    except (KeyError, OSError, ValueError):
        pass
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
