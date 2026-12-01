"""Frozen, independently controlled fixtures for later OFFICIAL live runs.

These tests execute only maintainer-authored fixture code and reference changes.
They make no model calls. The hidden suites live outside the developer project.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


CASES = {
    "python-symptom": {
        "language": "python", "category": "symptom_repair",
        "requirement": "购物收据金额不对：同一商品买多件时总额偏低，零数量和负数量也被当成正常订单。请定位并修复；quantity 必须是正整数，布尔值、零、负数和小数均应抛 ValueError。保持现有 API 和运费行为，补充真实回归测试。",
        "files": {
            "basket.py": "def subtotal(items):\n    return sum(item['price_cents'] for item in items)\n",
            "receipt.py": "from basket import subtotal\n\ndef total(items, shipping_cents=0):\n    if shipping_cents < 0:\n        raise ValueError('shipping must be nonnegative')\n    return subtotal(items) + shipping_cents\n",
            "test_existing.py": "import unittest\nfrom receipt import total\n\nclass Existing(unittest.TestCase):\n    def test_single(self):\n        self.assertEqual(total([{'price_cents':125,'quantity':1}],25),150)\n    def test_empty(self):\n        self.assertEqual(total([],25),25)\n",
        },
        "reference": {
            "basket.py": "def subtotal(items):\n    amount = 0\n    for item in items:\n        quantity = item['quantity']\n        if type(quantity) is not int or quantity <= 0:\n            raise ValueError('quantity must be a positive integer')\n        amount += item['price_cents'] * quantity\n    return amount\n",
        },
        "checks": "from receipt import total\nassert total([{'price_cents':125,'quantity':3},{'price_cents':20,'quantity':2}],15)==430\nassert total([],25)==25\nfor q in (0,-1,True,1.5):\n    try:\n        total([{'price_cents':100,'quantity':q}])\n    except ValueError:\n        pass\n    else:\n        raise AssertionError('invalid quantity accepted')\n",
    },
    "node-feature": {
        "language": "node", "category": "feature_regression",
        "requirement": "为现有商品检索 API 增加可选 options：prefix 大小写不敏感按商品 name 前缀筛选，offset/limit 在筛选后分页。省略 options 仍保持旧行为，不修改原始商品数组；非整数或负分页参数抛 RangeError。请完善导出并运行已有和新增测试。",
        "files": {
            "package.json": '{"type":"module","scripts":{"test":"node --test"}}\n',
            "catalog.mjs": "export const products = [{id:1,name:'Apple'},{id:2,name:'apricot'},{id:3,name:'Banana'}];\n",
            "search.mjs": "export function search(products) { return products.slice(); }\n",
            "index.mjs": "export { search } from './search.mjs';\nexport { products } from './catalog.mjs';\n",
            "test/existing.test.mjs": "import test from 'node:test';\nimport assert from 'node:assert/strict';\nimport {search, products} from '../index.mjs';\ntest('legacy all records',()=>{assert.deepEqual(search(products),products);assert.notEqual(search(products),products);});\n",
        },
        "reference": {
            "search.mjs": "export function search(products, options = {}) {\n const {prefix='',offset=0,limit=products.length}=options;\n if(!Number.isInteger(offset)||offset<0||!Number.isInteger(limit)||limit<0) throw new RangeError('paging');\n return products.filter(p=>p.name.toLowerCase().startsWith(prefix.toLowerCase())).slice(offset,offset+limit);\n}\n",
        },
        "checks": "const {search,products}=await import(moduleUrl('index.mjs'));\nconst before=JSON.stringify(products);\nassert.deepEqual(search(products,{prefix:'AP',offset:1,limit:1}),[{id:2,name:'apricot'}]);\nassert.deepEqual(search(products,{prefix:'no match'}),[]);\nassert.deepEqual(search(products,{limit:0}),[]);\nassert.equal(search(products).length,3);\nfor(const opts of [{offset:-1},{limit:1.5},{offset:true}]) assert.throws(()=>search(products,opts),RangeError);\nassert.equal(JSON.stringify(products),before);\n",
    },
    "python-cross-file": {
        "language": "python", "category": "cross_file_feature",
        "requirement": "给温度转换包加入摄氏、华氏、开尔文之间的双向转换入口 convert(value, from_unit, to_unit)，单位 c/f/k 大小写不敏感，结果低于绝对零度时报 ValueError。保留 c_to_f 旧入口，CLI 接受数值、源单位和目标单位，并输出数字。请跨模块实现和回归测试。",
        "files": {
            "temperature.py": "def c_to_f(value):\n    return value * 9 / 5 + 32\n",
            "cli.py": "import sys\nfrom temperature import c_to_f\n\nif __name__ == '__main__':\n    print(c_to_f(float(sys.argv[1])))\n",
            "test_existing.py": "import unittest\nfrom temperature import c_to_f\nclass Existing(unittest.TestCase):\n    def test_zero(self):\n        self.assertEqual(c_to_f(0),32)\n",
        },
        "reference": {
            "temperature.py": "def c_to_f(value):\n    return value * 9 / 5 + 32\n\ndef convert(value, from_unit, to_unit):\n    a,b = from_unit.lower(),to_unit.lower()\n    if a not in ('c','f','k') or b not in ('c','f','k'):\n        raise ValueError('unit')\n    c = value if a == 'c' else (value-32)*5/9 if a == 'f' else value-273.15\n    if c < -273.15-1e-10:\n        raise ValueError('absolute zero')\n    return c if b == 'c' else c_to_f(c) if b == 'f' else c+273.15\n",
            "cli.py": "import sys\nfrom temperature import c_to_f, convert\n\nif __name__ == '__main__':\n    print(convert(float(sys.argv[1]),sys.argv[2],sys.argv[3]) if len(sys.argv)>3 else c_to_f(float(sys.argv[1])))\n",
        },
        "checks": "import subprocess,sys\nfrom temperature import convert,c_to_f\nassert abs(convert(32,'F','K')-273.15)<1e-7\nassert abs(convert(0,'k','C')+273.15)<1e-7\nassert abs(convert(100,'c','f')-212)<1e-7\nassert c_to_f(0)==32\nfor value,a,b in [(-1,'k','c'),(-274,'c','f'),(0,'x','c')]:\n    try:\n        convert(value,a,b)\n    except ValueError:\n        pass\n    else:\n        raise AssertionError('invalid temperature accepted')\np=subprocess.run([sys.executable,'cli.py','32','f','k'],capture_output=True,text=True,check=True)\nassert abs(float(p.stdout.strip())-273.15)<1e-7\n",
    },
    "node-large": {
        "language": "node", "category": "large_project_repair",
        "requirement": "日报跨月份时会把上个月同一天的订单混进来，结果顺序也不稳定。请按传入 YYYY-MM 的月份精确筛选、再按完整日期升序返回每天合计（amountCents 为整数分），保持输入不变；修复导出入口并运行项目测试。项目文件较多，请按需定位和修改。",
        "files": {
            "package.json": '{"type":"module","scripts":{"test":"node --test"}}\n',
            "report/group.mjs": "export function groupDaily(rows) {\n const sums=new Map();\n for(const r of rows) {const day=r.date.slice(-2);sums.set(day,(sums.get(day)||0)+r.amountCents);}\n return [...sums].map(([date,amountCents])=>({date,amountCents}));\n}\n",
            "report/monthly.mjs": "import {groupDaily} from './group.mjs';\nexport function monthly(rows, month) { return groupDaily(rows); }\n",
            "index.mjs": "export {monthly} from './report/monthly.mjs';\n",
            "test/existing.test.mjs": "import test from 'node:test';\nimport assert from 'node:assert/strict';\nimport {monthly} from '../index.mjs';\ntest('empty report',()=>assert.deepEqual(monthly([],'2026-11'),[]));\n",
            **{f"modules/reference_{index:02d}.mjs": "// maintainer fixture padding " + "x" * 7200 + f"\nexport const reference_{index:02d}={index};\n" for index in range(42)},
        },
        "reference": {
            "report/group.mjs": "export function groupDaily(rows) {\n const sums=new Map();\n for(const r of rows) sums.set(r.date,(sums.get(r.date)||0)+r.amountCents);\n return [...sums].sort(([a],[b])=>a.localeCompare(b)).map(([date,amountCents])=>({date,amountCents}));\n}\n",
            "report/monthly.mjs": "import {groupDaily} from './group.mjs';\nexport function monthly(rows, month) { return groupDaily(rows.filter(r=>r.date.startsWith(month+'-'))); }\n",
        },
        "checks": "const {monthly}=await import(moduleUrl('index.mjs'));\nconst rows=[{date:'2026-11-03',amountCents:100},{date:'2026-10-03',amountCents:900},{date:'2026-11-01',amountCents:30},{date:'2026-11-03',amountCents:20}];\nconst before=JSON.stringify(rows);\nassert.deepEqual(monthly(rows,'2026-11'),[{date:'2026-11-01',amountCents:30},{date:'2026-11-03',amountCents:120}]);\nassert.deepEqual(monthly(rows,'2026-12'),[]);\nassert.equal(JSON.stringify(rows),before);\n",
    },
}


def make_case(root: Path, name: str):
    case = CASES[name]
    project = root / name / "project"
    private = root / name / "maintainer-private"
    project.mkdir(parents=True)
    private.mkdir()
    files = {}
    for relative, content in case["files"].items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")
        files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    if case["language"] == "python":
        suite = private / "acceptance.py"
        suite.write_text("import sys\nsys.path.insert(0,sys.argv[1])\n" + case["checks"], encoding="utf-8")
        command = [sys.executable, str(suite), str(project)]
        project_command = [sys.executable, "-m", "unittest", "discover", "-v"]
    else:
        suite = private / "acceptance.mjs"
        suite.write_text("import assert from 'node:assert/strict';\nimport {pathToFileURL} from 'node:url';\nimport path from 'node:path';\nconst moduleUrl=(relative)=>pathToFileURL(path.join(process.argv[2],relative)).href;\n" + case["checks"], encoding="utf-8")
        command = ["node", str(suite), str(project)]
        project_command = ["node", "--test"]
    manifest = {"id": name, "category": case["category"], "language": case["language"],
                "requirement": case["requirement"], "baseline_files": files,
                "source_file_count": len(files), "source_bytes": sum((project / p).stat().st_size for p in files),
                "maintainer_sha256": hashlib.sha256(suite.read_bytes()).hexdigest(),
                "project_command": project_command, "maintainer_command": command,
                "model": "deepseek-flash", "base_url": "https://api.deepseek.com",
                "live_model_status": "NOT_RUN"}
    (root / name / "preregister.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return project, private, manifest


def run_control(project, command):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(command, cwd=project, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=20, env=env)
    return {"command": command, "cwd": str(project), "exit_code": completed.returncode,
            "stdout": completed.stdout, "stderr": completed.stderr}


def verify_controls(root: Path, name: str):
    project, private, manifest = make_case(root, name)
    baseline = run_control(project, manifest["maintainer_command"])
    existing = run_control(project, manifest["project_command"])
    assert baseline["exit_code"] != 0, f"{name}: negative control must fail"
    assert existing["exit_code"] == 0, f"{name}: existing project baseline failed: {existing}"
    original = {path: (project / path).read_bytes() for path in CASES[name]["reference"]}
    for relative, text in CASES[name]["reference"].items():
        (project / relative).write_text(text, encoding="utf-8", newline="")
    positive = run_control(project, manifest["maintainer_command"])
    regression = run_control(project, manifest["project_command"])
    assert positive["exit_code"] == 0, f"{name}: positive control failed: {positive}"
    assert regression["exit_code"] == 0, f"{name}: reference regression failed: {regression}"
    for relative, content in original.items():
        (project / relative).write_bytes(content)
    for cache in project.rglob("__pycache__"):
        for child in cache.iterdir():
            child.unlink()
        cache.rmdir()
    assert all(hashlib.sha256((project / p).read_bytes()).hexdigest() == h
               for p, h in manifest["baseline_files"].items())
    evidence = {"source": "maintainer-authored controls, zero model calls", "baseline_negative": baseline,
                "existing_baseline": existing, "reference_positive": positive, "reference_regression": regression,
                "baseline_restored": True}
    (private / "control-evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    return evidence


@pytest.mark.parametrize("name", CASES)
def test_frozen_real_run_fixture_positive_and_negative_controls(tmp_path, name):
    verify_controls(tmp_path, name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    for identity in CASES:
        verify_controls(output, identity)
    print(json.dumps({"fixtures": list(CASES), "controls": "passed", "model_calls": 0}, ensure_ascii=False))
