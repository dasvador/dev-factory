"""Guards for the AL2023 Lightsail migration.

amazon_linux_2 is deprecated (CreateInstances → NotFoundException), which was
failing every prod deploy. We pin amazon_linux_2023 and must NOT unconditionally
recreate the dnf symlink (that would loop dnf→yum→dnf on AL2023 and break the
package manager).
"""
import inspect

from app.services import lightsail_service


def test_blueprint_is_al2023():
    assert lightsail_service.BLUEPRINT == "amazon_linux_2023"


def test_dnf_symlink_is_guarded():
    src = inspect.getsource(lightsail_service)
    # guarded form present
    assert "command -v dnf" in src
    # the dangerous unconditional form must not appear as a standalone command
    assert '"sudo ln -sf /usr/bin/yum /usr/bin/dnf"' not in src
