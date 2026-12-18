# Throwaway probe for #121: must fail so docker-publish skips the image builds.
def test_probe_121_fails():
    assert False, "deliberate failure (issue #121 probe)"
