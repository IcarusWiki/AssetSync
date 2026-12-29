"""What the client really sends for an upload."""

import pytest

from assetsync.wiki import MediaWikiClient


@pytest.mark.parametrize("ignore", [True, False])
def test_ignorewarnings_is_only_sent_when_wanted(ignore):
    # MediaWiki reads a yes/no parameter as yes whenever it is present, also "0".
    client = MediaWikiClient("https://wiki.invalid/api.php", user_agent="test", min_edit_interval_seconds=0)
    client.csrf_token = "token"
    sent = []
    client._request_json = lambda request: sent.append(request.data) or {"upload": {"result": "Success"}}
    client.upload_file("X.png", b"data", comment="c", text="t", ignore_warnings=ignore)
    assert (b'name="ignorewarnings"' in sent[0]) is ignore
