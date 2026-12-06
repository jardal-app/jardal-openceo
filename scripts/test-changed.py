import argparse
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROJECT_CONFIG = "projects/jardal-openceo/project.yaml"
PATHS = ("tests/", "openceo-core/", "scripts/", "automatico.py",
         "AGENTS.md", "CLAUDE.md", PROJECT_CONFIG)
RELATED_TESTS = {
    "AGENTS.md": ("tests/test_claude_md_short_327.py",),
    "CLAUDE.md": ("tests/test_claude_md_short_327.py",),
    PROJECT_CONFIG: ("tests/test_tier_s_config_validation.py",),
    "automatico.py": ("tests/test_automatico_prompt_349.py",),
    "openceo-core/agents/dev/session.py": (
        "tests/test_tier_s_contract.py", "tests/test_coding_tool_routing.py",
    ),
    "openceo-core/agents/dev/tier_s/": ("tests/test_tier_s_contract.py",),
    "openceo-core/config_loader.py": ("tests/test_tier_s_config_validation.py",),
    "openceo-core/dispatcher.py": ("tests/test_coding_tool_routing.py",),
}


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root)


def changed_paths(root, base):
    reference = "HEAD"
    if base:
        commit = git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
        reference = git(root, "merge-base", "HEAD", os.fsdecode(commit).strip()).decode().strip()
    tracked = git(root, "diff", "--name-only", "--no-renames", "-z", reference, "--", *PATHS)
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", *PATHS)
    return {os.fsdecode(path) for path in (tracked + untracked).split(b"\0") if path}


def is_test_file(path):
    return path.name.startswith("test_") and path.suffix == ".py"


def select_tests(root, paths):
    tests = set()
    for path in paths:
        source = Path(path)
        if source.parts[0] == "tests" and is_test_file(source):
            tests.add(path)
        elif source.suffix == ".py" and source.parts[0] != "tests":
            names = (source.stem, f"{source.parent.name}_{source.stem}")
            for name in names:
                stem = name.replace("-", "_")
                for pattern in (f"test_{stem}.py", f"test_{stem}_[0-9]*.py"):
                    tests.update(str(test.relative_to(root)) for test in (root / "tests").glob(pattern))
        tests.update(RELATED_TESTS.get(path, ()))
        for parent in source.parents:
            tests.update(RELATED_TESTS.get(f"{parent.as_posix()}/", ()))
    return sorted(path for path in tests if (root / path).is_file())


def main(argv=None):
    parser = argparse.ArgumentParser(description="Ejecuta solo las pruebas relacionadas con cambios de Git.")
    parser.add_argument("--base", help="Incluye los commits desde el ancestro común con esta referencia.")
    parser.add_argument("--list", action="store_true", help="Muestra los archivos seleccionados sin ejecutar pytest.")
    parser.add_argument("tests", nargs="*", help="Archivos tests/test_*.py o nodos adicionales de pytest.")
    args = parser.parse_args(argv)
    try:
        tests = select_tests(ROOT, changed_paths(ROOT, args.base))
    except subprocess.CalledProcessError:
        parser.exit(2, "No se pudo calcular el diff de Git.\n")

    explicit_files = set()
    for target in args.tests:
        path = (ROOT / target.split("::", 1)[0]).resolve()
        if not path.is_relative_to(ROOT / "tests") or not is_test_file(path) or not path.is_file():
            parser.error(f"Se esperaba un archivo de pruebas o un nodo existente en tests/: {target}")
        explicit_files.add(path)
    targets = [target for target in tests if (ROOT / target).resolve() not in explicit_files]
    targets.extend(dict.fromkeys(args.tests))
    if not targets:
        print("Git no seleccionó pruebas. Puedes indicar un archivo o nodo relacionado.")
        return 0
    print("\n".join(targets), flush=True)
    if args.list:
        return 0

    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-m", "not live and not e2e", "--", *targets],
        cwd=ROOT, env=env,
    )
    if run.returncode == 5:
        print("Pytest no encontró pruebas de validación local en los archivos seleccionados.")
        return 0
    return run.returncode


if __name__ == "__main__":
    sys.exit(main())
