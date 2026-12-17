"""An enabled Data Olympus section needs no Agora objects or assets."""
import pytest

from data_olympus.ui import Link, Section, Shell


def test_section_navigation_is_per_app_and_feature_assets_stay_local():
    a, b = Section("One", "/one/"), Section("Two", "/two/")
    shell = Shell()
    shell.sections.extend((a, b))
    html = shell.workspace(b, "Overview", user="A & B", content="<h1>Overview</h1>",
                           links=[Link("List & filter", "/two/?a=1&b=2", "", True)])
    assert "<title>Overview · Two · Data Olympus</title>" in html
    assert 'href="/one/"' in html and 'aria-label="Two"' in html
    assert 'href="/two/?a=1&amp;b=2" aria-current="page">List &amp; filter' in html
    assert 'href="/ui/shell.css"' in html and "A &amp; B" in html
    assert "agora" not in html.lower() and "board.js" not in html
    assert not Shell().sections


@pytest.mark.parametrize("root", ["https://example.com/", "//example.com/", "/\\example.com/"])
def test_section_root_stays_on_this_server(root):
    with pytest.raises(ValueError):
        Section("Other", root)
