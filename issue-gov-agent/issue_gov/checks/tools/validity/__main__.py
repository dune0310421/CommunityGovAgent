"""从标准输入读取单条 Issue，指定 --profile 时按分类继续验证。"""

import argparse
import json
import os
import sys

from dotenv import dotenv_values

from common.errors import ProcessingError
from issue_gov.settings import _bounded_int, _model_keys
from issue_gov.paths import env_file
from .run import analyze


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=argparse.FileType("r", encoding="utf-8"),
                        help="可信的本地仓库验证配置 JSON")
    parser.add_argument("--env-file", type=argparse.FileType("r", encoding="utf-8"))
    args = parser.parse_args()
    if args.env_file:
        with args.env_file as stream:
            env = dotenv_values(stream=stream, interpolate=False)
    else:
        env = {**dotenv_values(env_file(), interpolate=False), **os.environ}
    try:
        keys, key, failover = _model_keys(env, lambda name: env.get(name) or env.get("AGENT_API_KEY") or "")
        retries = min(1, _bounded_int(env, "LLM_KEY_RETRIES", 1, upper=10))
        issue = json.load(sys.stdin)
        if not isinstance(issue, dict) or "title" not in issue:
            parser.error("请输入包含 title 的单条 Issue JSON 对象")
        model, url = env.get("LLM_MODEL") or "", env.get("LLM_BASE_URL") or ""
        profile = None
        if args.profile:
            with args.profile as stream:
                profile = json.load(stream)
            if not isinstance(profile, dict):
                parser.error("仓库配置应为 JSON 对象")
        result = analyze(issue, profile, agent_api_key=key, model=model, base_url=url,
                         agent_api_keys=keys if failover else None, retries=retries)
    except (ValueError, ProcessingError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
