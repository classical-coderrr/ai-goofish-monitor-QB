"""新增分词依赖的发行锁及许可声明闭合校验，不依赖已有发行包缓存。"""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("semantic_notice_contract", ROOT / "scripts/portable/portable_notice_contract.py")
contract = importlib.util.module_from_spec(spec)
spec.loader.exec_module(contract)


def inventory():
    value = json.loads((ROOT / "scripts/portable/third-party-notices/inventory.json").read_text(encoding="utf-8"))
    value['notice_complete'] = True
    for row in value['components']:
        if row['component'] in contract.REQUIRED_NON_WHEEL_COMPONENTS:
            _, filename, _ = contract.REQUIRED_NON_WHEEL_COMPONENTS[row['component']]
            row['file'] = f"third-party-notices/{row['component']}/{filename}"
    return value


def test_dependency_locks_and_verified_source_license_cover_all_distributions():
    path = ROOT / "scripts/portable/requirements-python.lock.txt"
    value = inventory()
    assert contract.load_locked_distributions(path)['jieba'][1] == '0.42.1'
    contract.validate_notice_inventory(value, path)
    row = next(row for row in value['components'] if row['component'] == 'python-jieba-license')
    assert hashlib.sha256((ROOT / row['notice_source']).read_bytes()).hexdigest() == row['evidence_sha256']
    assert hashlib.sha256((ROOT / row['notice_source']).read_bytes().rstrip(b'\n')).hexdigest() == row['source_sha256']
    assert row['source_url'] == 'https://raw.githubusercontent.com/fxsjy/jieba/v0.42.1/LICENSE'
    for relative in ('requirements.txt', 'scripts/portable/requirements-python.in'):
        assert 'jieba==0.42.1' in (ROOT / relative).read_text(encoding='utf-8')


def test_portable_paths_match_the_updated_requirements_identity():
    source = ROOT / 'scripts/portable'
    lock = json.loads((source / 'python-runtime.lock.json').read_text(encoding='utf-8'))
    requirements_hash = hashlib.sha256((source / lock['requirements_lock']).read_bytes()).hexdigest()
    identity = hashlib.sha256((lock['sha256'] + '\n' + requirements_hash + '\n').encode('utf-8')).hexdigest()[:12]
    runtime_name = f"python-{lock['version']}-{identity}-{lock['platform']}"
    for filename in ('build-portable-bundle.py', 'prepare-browser.ps1'):
        assert runtime_name in (source / filename).read_text(encoding='utf-8')
    for row in inventory()['components']:
        if row['notice_source'].startswith('.tmp/dependencies/portable-python/'):
            assert '/' + runtime_name + '/' in row['notice_source']
    prepare = (source / 'prepare-python.ps1').read_text(encoding='utf-8')
    assert "'--only-binary', ':all:'" in prepare
    assert "'--no-binary', 'jieba'" in prepare
    assert "'--build-constraints'" in prepare
    assert 'setuptools==84.2.1' in (source / 'requirements-build.in').read_text(encoding='utf-8')


@pytest.mark.parametrize('tamper', ['remove', 'hash', 'version'])
def test_source_license_exception_remains_fail_closed(tamper):
    value = inventory()
    row = next(row for row in value['components'] if row['component'] == 'python-jieba-license')
    if tamper == 'remove':
        value['components'].remove(row)
    elif tamper == 'hash':
        row['evidence_sha256'] = '0' * 64
    else:
        row['version'] = '0.42.0'
    with pytest.raises(ValueError):
        contract.validate_notice_inventory(value, ROOT / 'scripts/portable/requirements-python.lock.txt')
