"""The search filters of the torrent list, run in Node because the interface has no build step."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "pytorrent" / "static" / "js"
NODE = shutil.which("node")

ROWS = [
    {"hash": "A" * 40, "name": "Debian 12 netinst", "label": "linux", "status": "Stopped", "size": 5 * 1024**3, "ratio": 0.4, "path": "/data/iso"},
    {"hash": "B" * 40, "name": "Arch Linux arm64", "label": "linux, iso", "status": "Seeding", "size": 900 * 1024**2, "ratio": 2.5, "path": "/data/iso"},
    {"hash": "C" * 40, "name": "Żółw-Group (2020)", "label": "", "status": "Downloading", "size": 20 * 1024**3, "ratio": 0, "path": "/data/tv", "error": "Tracker: refused"},
]
SCRIPT = """
import fs from 'node:fs';
const source=name=>{ const text=fs.readFileSync(process.argv[2]+'/'+name,'utf8'); return JSON.parse(text.slice(text.indexOf('"'),text.lastIndexOf('"')+1)); };
const search=source('searchHealth.js');
const {rows,queries}=JSON.parse(fs.readFileSync(0,'utf8'));
const code=source('torrentSearchQuery.js')+search.slice(0,search.indexOf('function torrentRatio'))+';return torrentMatchesSearch;';
const matches=Function('trackerRowsForHash','torrentErrorLog','torrentHasError','labelNames',code)(
  h=>h[0]==='A'?[{domain:'tracker.debian.org'}]:[], t=>t.error||null, t=>!!t.error, v=>String(v||'').split(/[,;|]+/).map(x=>x.trim()).filter(Boolean));
console.log(JSON.stringify(queries.map(q=>rows.filter(t=>matches(t,q)).map(t=>t.hash[0]).join(''))));
"""


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_search_filters(tmp_path):
    expected = {
        "": "ABC", "debian": "A", "linux iso": "AB", "zołw": "C", "zo": "C", "a" * 40: "A",
        "label:linux": "AB", "label:=iso": "B", "label:none": "C", "-label:linux": "C",
        "size:>1gb": "AC", "size>1gb": "AC", "size:>=4.5gb ratio:<1": "AC", "size:<1gb": "B",
        "status:error": "C", "status:seeding": "B", "tracker:debian.org": "A",
        "-debian": "BC", "-arch -debian": "C", '"arch linux"': "B", '-"arch linux"': "AC",
        "Żółw-Group (2020)": "C",
        "size:>": "ABC", "size:>x label:iso": "B", "foo:bar": "",
    }
    script = tmp_path / "search.mjs"
    script.write_text(SCRIPT, encoding="utf-8")
    result = subprocess.run([NODE, str(script), str(JS)], input=json.dumps({"rows": ROWS, "queries": list(expected)}), capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert dict(zip(expected, json.loads(result.stdout))) == expected


RUNTIME = """
import fs from 'node:fs';
import path from 'node:path';
const dir=process.argv[2];
const list=fs.readFileSync(path.join(dir,'app.js'),'utf8');
const names=[...list.matchAll(/\\['\\.\\/(\\w+\\.js)', '\\w+'\\]/g)].map(m=>m[1]);
const text=names.map(name=>{ const raw=fs.readFileSync(path.join(dir,name),'utf8'); return JSON.parse(raw.slice(raw.indexOf('"'),raw.lastIndexOf('"')+1)); }).join('\\n');
new Function('io',text);
const missing=fs.readdirSync(dir).filter(name=>name.endsWith('.js') && !names.includes(name));
const logs=text.slice(text.indexOf('  function operationLogRowHtml('),text.indexOf('  function operationLogTable('));
const row=Function('esc','operationLogViewPrefs','operationLogRowCells','operationLogColumns','operationLogDetailsCell',logs+';return operationLogRowHtml;')(String,()=>({showDetails:false}),()=>['a','b'],()=>[1,2],()=>'details');
console.log(JSON.stringify({count:names.length,missing,plain:row({id:7}),details:row({id:7},true),
  pager:[...text.matchAll(/loadOperationLogs\\((?:Math|operationLogsPage)/g)].length}));
"""


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_modules_form_one_valid_program(tmp_path):
    script = tmp_path / "runtime.mjs"
    script.write_text(RUNTIME, encoding="utf-8")
    result = subprocess.run([NODE, str(script), str(JS)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["count"] > 80
    assert set(data["missing"]) == {"app.js", "actionFeedback.js", "initialLoaderProgress.js"}
    assert data["plain"].count('data-log-id="7"') == 1 and data["details"].count('data-log-id="7"') == 2
    assert data["pager"] == 0
