"""无需登录令牌的短期签名报表页；自动查询进度并显示 Excel。"""

PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mardi 卫衣分析报表</title><style>
body{margin:0;background:#f3f6fa;color:#182536;font:16px/1.7 system-ui,sans-serif}
main{max-width:900px;margin:48px auto;padding:30px;background:white;border-radius:18px}
h1{font-size:26px;margin:0 0 12px}#status{font-size:20px;font-weight:600}small{color:#66758a}
progress{width:100%;height:20px;margin:16px 0}a{display:inline-block;background:#155eef;color:white;padding:12px 24px;border-radius:9px;text-decoration:none}
table{width:100%;table-layout:fixed;border-collapse:collapse;margin:24px 0}th,td{text-align:left;padding:12px;border-bottom:1px solid #e4e9f0;word-break:break-word}
th:first-child{width:55%}th:nth-child(2){width:15%}th:nth-child(3){width:30%}td:nth-child(2){white-space:nowrap}
.error{color:#b42318}#download[hidden]{display:none}@media(max-width:960px){main{margin:16px;padding:20px}}
</style></head><body><main>
<h1>Mardi 卫衣分析报表</h1><div id="status">正在读取进度…</div>
<progress id="progress" value="0" max="1"></progress><div id="counts"></div>
<p><a id="download" hidden>下载 Excel</a></p><div id="error" class="error"></div>
<small>分析完成后自动生成 Excel。第一页“全部结果”包含所有商品；其余三页按结论分类。通过仅表示满足当前筛选条件。</small>
<table><thead><tr><th>商品</th><th>结果</th><th>原因</th></tr></thead><tbody id="items"></tbody></table>
<small id="batch"></small></main><script>
const labels={queued:'排队中',running:'正在分析',completed:'分析完成',cancelled:'已取消',paused:'已暂停'};
const decisions={pass:'通过',exclude:'排除',review:'待复核',pending:'等待分析'};
async function refresh(){
  try{
    const response=await fetch(location.pathname+'/status'+location.search,{cache:'no-store'});
    const data=await response.json();
    if(!response.ok)throw new Error(data.error||'无法读取报表');
    const c=data.counts;
    document.getElementById('status').textContent=labels[data.status]||data.status;
    document.getElementById('counts').textContent=`完成 ${c.processed}/${c.total} · 通过 ${c.pass} · 排除 ${c.exclude} · 待复核 ${c.review}`;
    document.getElementById('progress').max=c.total;document.getElementById('progress').value=c.processed;
    document.getElementById('batch').textContent='批次编号：'+data.batch_id;
    document.getElementById('error').textContent=data.report_error||data.error||'';
    const body=document.getElementById('items');body.replaceChildren();
    for(const item of data.items){const row=document.createElement('tr');for(const value of [item.title,decisions[item.decision]||item.decision,item.reason||'']){const cell=document.createElement('td');cell.textContent=value;row.appendChild(cell);}body.appendChild(row);}
    if(data.download_url){const link=document.getElementById('download');link.href=data.download_url;link.hidden=false;}
    if(!data.done)setTimeout(refresh,3000);
  }catch(error){console.error('Mardi 报表读取失败',error);document.getElementById('error').textContent=error.message;}
}
refresh();</script></body></html>"""
