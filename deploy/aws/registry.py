#!/usr/bin/env python3
"""models.json, and what derives from it: site config and the instance policy.

As a command, for the operator scripts:
  registry.py names                      `key profile-name source` per model
  registry.py offered                    the model name of each, as the site knows it
  registry.py logs <account> <function>   the log statements of a Lambda role
  registry.py arns <listing.json>        {key: profile ARN} from list-inference-profiles
  registry.py policy <account> <arns> <dir>
                                         the instance role's policy, from {key: ARN}
                                         and <dir>/<key>.json, each profile's models
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def registry() -> dict:
    return json.loads((HERE / "models.json").read_text(encoding="utf-8"))


def base_model(source: str) -> str:
    return source.removeprefix("us.")


def config_models(arns: dict[str, str]) -> list[dict]:
    """The `models:` section of site config, the default model first."""
    data = registry()
    missing = [model["key"] for model in data["models"] if not arns.get(model["key"])]
    if missing:
        raise ValueError(f"no profile ARN for: {', '.join(missing)}")
    return [
        {
            "name": model["name"],
            "display_name": model["display_name"],
            "model": arns[model["key"]],
            "base_model_id": base_model(model["source"]),
            **data["common"],
            **model["config"],
        }
        for model in data["models"]
    ]


def instance_policy(account: str, profiles: dict[str, dict]) -> str:
    """The policy from {key: {"arn": profile, "models": [foundation model ARNs]}}.

    A system profile and its foundation models answer only through one of the
    application profiles, so every call is metered.
    """
    models = registry()["models"]
    applications = [profiles[model["key"]]["arn"] for model in models]
    sources = [f"arn:aws:bedrock:us-east-1:{account}:inference-profile/{model['source']}" for model in models]
    for model in models:
        foundation = profiles[model["key"]]["models"]
        wrong = [arn for arn in foundation if not arn.endswith(f"::foundation-model/{base_model(model['source'])}")]
        if wrong or not foundation:
            raise ValueError(f"profile {model['profile_name']} does not copy {model['source']}: {foundation}")
        sources += foundation
    text = (HERE / "policies" / "instance.template.json").read_text(encoding="utf-8")
    text = text.replace('"__PROFILE_ARNS__"', json.dumps(applications)).replace('"__SOURCE_ARNS__"', json.dumps(sources))
    return text.replace("__ACCOUNT__", account)


def log_statements(account: str, function: str) -> list[dict]:
    """A Lambda writes to its own log group, and to none whose name merely starts alike."""
    group = f"arn:aws:logs:us-east-1:{account}:log-group:/aws/lambda/{function}"
    return [
        # The simulator and IAM name a group with and without the trailing `:*`.
        {"Effect": "Allow", "Action": "logs:CreateLogGroup", "Resource": [group, f"{group}:*"]},
        {"Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"], "Resource": f"{group}:*"},
    ]


def profile_arns(listing: list[list[str]]) -> dict[str, str]:
    """{key: ARN} of the profiles named in the registry, from [[name, arn], ...]."""
    found = {}
    for model in registry()["models"]:
        matches = [arn for name, arn in listing if name == model["profile_name"]]
        if len(matches) > 1:
            raise ValueError(f"more than one inference profile is named {model['profile_name']}")
        if matches:
            found[model["key"]] = matches[0]
    return found


def main() -> None:
    command, *arguments = sys.argv[1:]
    try:
        if command == "names":
            for model in registry()["models"]:
                print(model["key"], model["profile_name"], model["source"])
        elif command == "offered":
            for model in registry()["models"]:
                print(model["name"])
        elif command == "logs":
            print(",".join(json.dumps(statement) for statement in log_statements(*arguments)))
        elif command == "arns":
            print(json.dumps(profile_arns(json.loads(Path(arguments[0]).read_text(encoding="utf-8")))))
        elif command == "policy":
            account, arns, directory = arguments
            profiles = {key: {"arn": arn, "models": json.loads((Path(directory) / f"{key}.json").read_text(encoding="utf-8"))} for key, arn in json.loads(Path(arns).read_text(encoding="utf-8")).items()}
            print(instance_policy(account, profiles))
        else:
            sys.exit(f"unknown command {command}")
    except ValueError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
