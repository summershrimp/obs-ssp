#!/usr/bin/env python3
"""Discover and initialize a staged package using the OBS 33 plugin loader."""

import argparse
import ctypes as c
import os
from pathlib import Path
import subprocess
import tempfile


class ModulePath(c.Structure):
    _fields_ = [("binary", c.c_char_p), ("data", c.c_char_p)]


class ModuleInfo(c.Structure):
    _fields_ = [("path_info", ModulePath), ("type", c.c_int), ("name", c.c_char_p)]


class ModuleFailure(c.Structure):
    _fields_ = [("failed_modules", c.POINTER(c.c_char_p)), ("count", c.c_size_t)]


def bind(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = args
    return function


def obs_path(path):
    return path.as_posix().encode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--libobs", required=True, type=Path)
    parser.add_argument("--stage", required=True, type=Path)
    parser.add_argument("--obs-version", default="33.0.3")
    args = parser.parse_args()
    libobs = args.libobs.resolve(strict=True)
    stage = args.stage.resolve(strict=True)
    if os.name == "nt":
        module = stage / "obs-ssp" / "obs-ssp.dll"
        connector = module.with_name("ssp-connector.exe")
        binary_path = stage / "%module%"
        data_path = binary_path / "data"
        locale_path = module.parent / "data" / "locale"
    else:
        [module] = stage.glob("lib/*/obs-modules/plugins/obs-ssp.so")
        connector = module.with_name("ssp-connector")
        binary_path = module.parent
        data_path = stage / "share" / "obs" / "obs-modules" / "plugins" / "%module%"
        locale_path = data_path.parent / "obs-ssp" / "locale"

    if not module.is_file() or not connector.is_file() or not (locale_path / "en-US.ini").is_file():
        raise RuntimeError("The package is missing the module, side-by-side connector, or locale")
    # No network traffic: launching without arguments should print usage. This
    # also catches a missing DLL required by the Windows connector.
    cli = subprocess.run([connector], capture_output=True, timeout=10, check=False)
    if b"usage" not in cli.stderr.lower():
        raise RuntimeError(f"Connector did not start correctly ({cli.returncode}): {cli.stderr!r}")

    # Keep Windows search locations alive until after OBS unloads the module.
    locations = [os.add_dll_directory(str(path)) for path in (libobs.parent, module.parent)] if os.name == "nt" else []
    try:
        obs = c.CDLL(str(libobs))
        get_version = bind(obs, "obs_get_version_string", c.c_char_p)
        version = get_version().decode()
        if version != args.obs_version and not version.startswith(args.obs_version + "-"):
            raise RuntimeError(f"Unexpected libobs version: {version}")
        startup = bind(obs, "obs_startup", c.c_bool, c.c_char_p, c.c_char_p, c.c_void_p)
        load = bind(obs, "obs_load_plugins", None, c.POINTER(ModuleInfo), c.POINTER(ModuleFailure))
        free_failure = bind(obs, "obs_module_failure_info_free", None, c.POINTER(ModuleFailure))
        post_load = bind(obs, "obs_post_load_modules", None)
        get_module = bind(obs, "obs_get_module", c.c_void_p, c.c_char_p)
        get_module_path = bind(obs, "obs_get_module_binary_path", c.c_char_p, c.c_void_p)
        get_owner = bind(obs, "obs_source_get_module", c.c_void_p, c.c_char_p)
        display_name = bind(obs, "obs_source_get_display_name", c.c_char_p, c.c_char_p)
        shutdown = bind(obs, "obs_shutdown", None)
        with tempfile.TemporaryDirectory(prefix="obs-ssp-smoke-") as tmp:
            if not startup(b"en-US", obs_path(Path(tmp)), None):
                raise RuntimeError("obs_startup failed")
            try:
                # OBS_MODULE_TYPE_PLUGIN = 2: explicitly exercise the modern loader.
                info = ModuleInfo(ModulePath(obs_path(binary_path), obs_path(data_path)), 2, None)
                failure = ModuleFailure()
                load(c.byref(info), c.byref(failure))
                try:
                    if failure.count:
                        raise RuntimeError(f"OBS plugin discovery reported {failure.count} failures")
                finally:
                    free_failure(c.byref(failure))
                post_load()
                handle = get_module(b"obs-ssp")
                if not handle or get_owner(b"ssp_source") != handle:
                    raise RuntimeError("OBS did not discover obs-ssp and register its ssp_source")
                if Path(get_module_path(handle).decode()).resolve() != module:
                    raise RuntimeError("OBS loaded obs-ssp outside the staged package")
                if display_name(b"ssp_source") != b"SSP Source":
                    raise RuntimeError("The SSP Source localized name was not loaded")
                print(f"PASS: OBS {version} discovered obs-ssp, loaded its locale, and registered ssp_source", flush=True)
            finally:
                shutdown()
    finally:
        for location in reversed(locations):
            location.close()


if __name__ == "__main__":
    main()
