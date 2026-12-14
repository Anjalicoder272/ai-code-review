import hashlib
import hmac

from app.security import verify_github_signature


def test_signature_checks():
    body = b'{"a":1}'
    good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert verify_github_signature("s3cret", body, good)
    assert not verify_github_signature("other", body, good)
    assert not verify_github_signature("s3cret", body + b" ", good)
    assert not verify_github_signature("s3cret", body, None)
    assert not verify_github_signature("", body, good)
    assert not verify_github_signature("s3cret", body, "sha1=" + good[7:])
