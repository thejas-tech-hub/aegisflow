"""Environment diagnostic report for AegisFlow edge perception dependencies."""

from __future__ import annotations

import importlib
import platform
import sys

import cv2
import numpy as np
import scipy


def _optional_version(module_name: str) -> str:
    """Return installed module version or a friendly not-installed label."""
    try:
        mod = importlib.import_module(module_name)
    except ImportError:
        return "not installed (lightweight mode)"
    return str(getattr(mod, "__version__", "installed"))


def main() -> None:
    """Print installed perception runtime versions without requiring heavy ML libs."""
    try:
        import torch

        torch_version = str(torch.__version__)
        cuda_available: bool = bool(torch.cuda.is_available())
        device_name: str = (
            str(torch.cuda.get_device_name(0)) if cuda_available else "CPU only"
        )
    except ImportError:
        torch_version = "not installed (lightweight mode)"
        cuda_available = False
        device_name = "CPU only"

    print("=== AegisFlow Perception Environment Report ===")
    print(f"OS / Platform : {platform.platform()}")
    print(f"Python        : {sys.version.split()[0]}")
    print(f"PyTorch       : {torch_version}")
    print(f"Inference Mode: {'GPU (CUDA)' if cuda_available else 'CPU'} [{device_name}]")
    print(f"Ultralytics   : {_optional_version('ultralytics')}")
    print(f"OpenCV        : {cv2.__version__}")
    print(f"Supervision   : {_optional_version('supervision')}")
    print(f"NumPy         : {np.__version__}")
    print(f"SciPy         : {scipy.__version__}")
    print(f"Librosa       : {_optional_version('librosa')}")
    print("Status        : OK")


if __name__ == "__main__":
    main()
