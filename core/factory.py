from pathlib import Path

from core.api import Services


# тут выбирается, какой бэкенд использовать
def create_services() -> Services:
    from core.editor import RealEditor
    from core.library import RealLibrary
    from core.playback import RealPlayback

    project_root = Path(__file__).resolve().parent.parent
    storage_path = project_root / "cache" / "library.json"

    library = RealLibrary(storage_path=storage_path)
    return Services(library, RealPlayback(), RealEditor(library))