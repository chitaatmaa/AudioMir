from core.api import Services


def create_services(settings=None) -> Services:
    from core.editor import RealEditor
    from core.library import RealLibrary
    from core.playback import RealPlayback

    library = RealLibrary()
    return Services(library, RealPlayback(), RealEditor(library, settings=settings))