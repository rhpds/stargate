"""The repository is public, so it needs a license, and the three statements of
that license have to agree.

On 2026-12-09 `rhpds/stargate` was a public repository with no `LICENSE` file
and a README that ended with "Internal Red Hat use." — which is what
*copyright reserved* looks like to anyone deciding whether they may use it.
`docs/strategy/oss-extraction-plan.md` D2 assumes Apache-2.0, and the OSS repo cannot
carry a different license from the code it is extracted from.

The failure mode is drift between the three places the license is stated:
`LICENSE` (the text), `pyproject.toml` (the metadata a package consumer reads),
and `README.md` (the first thing a human reads). These pin all three.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LICENSE = ROOT / "LICENSE"


class TestTheLicenseFileIsTheRealText:
    def test_it_exists(self):
        assert LICENSE.is_file(), (
            "a public repository with no LICENSE is all-rights-reserved, which "
            "is not what this project intends"
        )

    def test_it_is_apache_2_0_and_not_a_summary(self):
        text = LICENSE.read_text()
        landmarks = [
            "Apache License",
            "Version 2.0, January 2004",
            "TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION",
            "END OF TERMS AND CONDITIONS",
            "APPENDIX: How to apply the Apache License to your work",
        ]
        missing = [line for line in landmarks if line not in text]
        assert not missing, f"LICENSE is not the Apache-2.0 text, missing: {missing}"

    def test_the_terms_were_not_edited(self):
        """Nine numbered sections plus the appendix; a trimmed license is not one."""
        text = LICENSE.read_text()
        sections = [
            "1. Definitions.",
            "2. Grant of Copyright License.",
            "3. Grant of Patent License.",
            "4. Redistribution.",
            "5. Submission of Contributions.",
            "6. Trademarks.",
            "7. Disclaimer of Warranty.",
            "8. Limitation of Liability.",
            "9. Accepting Warranty or Additional Liability.",
        ]
        missing = [section for section in sections if section not in text]
        assert not missing, f"LICENSE is truncated, missing: {missing}"


class TestTheLicenseIsStatedTheSameEverywhere:
    def test_pyproject_declares_it(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        declared = project.get("license", {})
        text = declared.get("text") if isinstance(declared, dict) else declared
        assert text == "Apache-2.0", (
            "the package metadata is what a consumer sees after `pip install`; "
            f"it says {text!r}"
        )

    def test_the_readme_points_at_the_file(self):
        readme = (ROOT / "README.md").read_text()
        assert "LICENSE" in readme
        assert "Apache-2.0" in readme

    def test_the_readme_no_longer_claims_internal_only_use(self):
        readme = (ROOT / "README.md").read_text()
        assert "Internal Red Hat use" not in readme, (
            "this was the whole licensing statement before Apache-2.0, and it "
            "contradicts a public repository"
        )
