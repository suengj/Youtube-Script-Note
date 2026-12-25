"""The indexed manifest checks must decide exactly what the pairwise scans they replaced decided."""
import copy
import random

import pytest

import drive_api_sink
from scripts.drive_yt_summary import manifest


def _tokens(item):
    return {(k, str(item.get(k) or "").strip()) for k in ("drive_file_id", "video_id", "file")
            if str(item.get(k) or "").strip()}


def _scan_retains(before, after):
    return all(any(_tokens(a) & _tokens(b) for b in after["items"]) for a in before["items"])


def _scan_restore(doc, priors):
    """The former pairwise search, for flat items."""
    items, changed = copy.deepcopy(doc["items"]), False
    for prior in priors:
        for item in prior["items"]:
            matches = [c for c in items if _tokens(item) & _tokens(c)]
            if len(matches) > 1:
                raise ValueError("ambiguous")
            if matches:
                for key, value in item.items():
                    if key not in matches[0]:
                        matches[0][key] = value
                        changed = True
            elif _tokens(item):
                items.append(dict(item))
                changed = True
    return {"items": items}, changed


def _items(rng):
    keys = {"drive_file_id": "d", "video_id": "v", "file": "f", "title": "t"}
    return {"items": [{k: rng.choice(["", f"{p}{rng.randrange(12)}"]) for k, p in keys.items() if rng.random() < .6}
                      for _ in range(rng.randrange(5))]}


def test_indexed_checks_agree_with_the_pairwise_scans():
    rng, seen = random.Random(2752), set()
    for _ in range(4000):
        doc, priors = _items(rng), [_items(rng) for _ in range(2)]
        assert drive_api_sink._manifest_retains_items(doc, priors[0]) == _scan_retains(doc, priors[0])
        try:
            expected = _scan_restore(doc, priors)
        except ValueError:
            seen.add("ambiguous")
            with pytest.raises(ValueError, match="ambiguous"):
                manifest.restore_missing_manifest_fields(doc, priors)
        else:
            seen.add(expected[1])
            assert manifest.restore_missing_manifest_fields(doc, priors) == expected
    assert seen == {"ambiguous", True, False}
