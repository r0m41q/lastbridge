from lastbridge.app import create_app
from lastbridge.bootstrap import Providers


def make_app(settings, metabrainz=None, listenbrainz=None):
    # Imported on invocation to avoid a fixture/fake import cycle.
    from support.audio import FakeAudio
    from support.catalog import FakeProvider
    from support.listenbrainz import FakeListenBrainz

    return create_app(
        settings,
        start_workers=False,
        providers=Providers(
            metadata=FakeProvider(),
            audio=FakeAudio(),
            metabrainz=metabrainz,
            # Never the real service: tests make no network calls.
            listenbrainz=listenbrainz or FakeListenBrainz(),
        ),
    )
