from agencution.testing import run_public_demo


def main() -> None:
    out = run_public_demo()
    print(
        f"results={out['results']} denials={out['denials']} "
        f"read_calls={out['read_calls']} write_calls={out['write_calls']}"
    )


if __name__ == "__main__":
    main()
