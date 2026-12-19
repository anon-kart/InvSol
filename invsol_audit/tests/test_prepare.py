import importlib.util
from pathlib import Path

PREPARE = Path(__file__).resolve().parents[2] / "scripts" / "rq5_prepare.py"


def prepare():
    spec = importlib.util.spec_from_file_location("rq5_prepare", PREPARE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CODE = "608060405234801561001057600080fd5b50"
IPFS = "a2646970667358221220" + "ab" * 32 + "64736f6c63430008180033"
BZZR1 = "a265627a7a72315820" + "cd" * 32 + "64736f6c634300051000" + "32"
BZZR0 = "a165627a7a72305820" + "ef" * 32 + "0029"
ARGS = "00" * 12 + "11" * 20 + "%064x" % 1000


def test_arguments_follow_the_last_metadata():
    found = prepare().constructor_arguments("0x" + CODE + IPFS + CODE + IPFS + ARGS)
    assert found == ARGS


def test_older_metadata_formats_are_recognised():
    module = prepare()
    assert module.constructor_arguments(CODE + BZZR1 + ARGS) == ARGS
    assert module.constructor_arguments(CODE + BZZR0 + ARGS) == ARGS


def test_no_arguments_or_a_broken_tail_gives_none():
    module = prepare()
    assert module.constructor_arguments(CODE + IPFS) is None
    assert module.constructor_arguments(CODE + IPFS + ARGS[:-2]) is None
    assert module.constructor_arguments(CODE) is None
    assert module.constructor_arguments("") is None
