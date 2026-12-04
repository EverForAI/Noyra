from __future__ import annotations

import pickle


def test_integrity_runtime_controller_import_paths_preserve_class_identity() -> None:
    from noyra.core import IntegrityRuntimeController as package_controller
    from noyra.core import integrity
    from noyra.core.integrity import IntegrityRuntimeController as facade_controller
    from noyra.core.integrity_runtime import IntegrityRuntimeController as runtime_controller

    assert package_controller is facade_controller is runtime_controller
    assert facade_controller.__module__ == "noyra.core.integrity_runtime"
    assert "IntegrityRuntimeController" in dir(integrity)
    assert pickle.loads(pickle.dumps(facade_controller)) is facade_controller
