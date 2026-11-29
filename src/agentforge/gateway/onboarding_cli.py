"""Interactive operator client; approval is never an MCP tool."""

import getpass
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from agentforge.gateway.onboarding import numeric_loopback


def review_command(args):
    target = urlsplit(args.gateway_url)
    request_id = UUID(args.request_id)
    if (
        target.scheme not in ("http", "https")
        or not numeric_loopback(target.hostname or "")
        or target.username is not None
        or target.query
        or target.fragment
        or target.path not in ("", "/")
        or not sys.stdin.isatty()
    ):
        raise ValueError(
            "Use a local operator terminal and numeric loopback Gateway URL"
        )
    if args.token_file:
        with Path(args.token_file).open(encoding="ascii") as stream:
            token = stream.read(258).strip()
    else:
        token = getpass.getpass("Owner credential: ").strip()
    if not 32 <= len(token) <= 256 or not token.isascii():
        raise ValueError("Invalid operator credential")
    url = f"{target.scheme}://{target.netloc}/onboarding/{request_id}"
    try:
        with httpx.Client(
            headers={"Authorization": "Bearer " + token},
            trust_env=False,
            follow_redirects=False,
            timeout=20,
        ) as client:
            response = client.get(url)
            response.raise_for_status()
            review = response.json()
            if review["state"] != "pending":
                print(json.dumps(review))
                return 0
            print(
                json.dumps(
                    {
                        key: review[key]
                        for key in (
                            "root_path",
                            "client_id",
                            "worker_id",
                            "agent_id",
                            "egress",
                        )
                    },
                    ensure_ascii=True,
                    indent=2,
                )
            )
            decision = input("Type approve or reject (Enter leaves pending): ").strip()
            if decision not in ("approve", "reject"):
                print("No change.")
                return 0
            result = client.post(
                url, json={"review_id": review["review_id"], "decision": decision}
            )
            result.raise_for_status()
            print(json.dumps(result.json()))
            return 0
    except httpx.HTTPStatusError as error:
        print(
            f"Onboarding review refused (HTTP {error.response.status_code}).",
            file=sys.stderr,
        )
        return 1
    except httpx.RequestError:
        print(
            "Review connection failed. Re-open the request to check its state.",
            file=sys.stderr,
        )
        return 1
