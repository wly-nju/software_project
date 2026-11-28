"""Validate design deliverables and build the course ZIP. Does not mutate Git."""
from pathlib import Path
import hashlib,json,re,shutil,subprocess,zipfile,xml.etree.ElementTree as ET
from pypdf import PdfReader
ROOT=Path(__file__).resolve().parents[1];WORKSPACE=ROOT.parents[2]
def sha(data):return hashlib.sha256(data).hexdigest()
state=json.loads((ROOT/'过程记录/交付状态.json').read_text(encoding='utf-8'))
trace=json.loads((ROOT/'过程记录/需求设计追踪.json').read_text(encoding='utf-8'))
ids=[r[0] for r in trace['requirements']]
assert sorted(ids)==[f'REQ-{i:03}' for i in range(1,41)]
pumls=sorted((ROOT/'UML').glob('*.puml'));assert len(pumls)==11
assert {p.stem for p in pumls}=={p.stem for p in (ROOT/'UML').glob('*.png')}
kindcounts={k:sum(k in p.stem for p in pumls) for k in ['组件图','用例图','类图','状态图','时序图','部署图']}
assert all(n>0 for n in kindcounts.values())
for p in pumls:
    t=p.read_text(encoding='utf-8');assert '@startuml' in t and '@enduml' in t
uis=sorted((ROOT/'UI界面').glob('*.png'));assert len(uis)==29
catalog=json.loads((ROOT/'UI界面/界面目录.json').read_text(encoding='utf-8'));assert len(catalog)==28
covered={m for s in catalog for m in s['module'].split('/')}
assert covered=={f'M{i:02}' for i in range(1,12)}
boards=ET.parse(ROOT/'UI界面/原型/票遇界面设计.drawio').getroot().findall('diagram')
assert len(boards)==29
assert all(len(b.findall('.//mxCell'))>20 for b in boards)
prototype=json.loads((ROOT/'过程记录/原型自动检查.json').read_text(encoding='utf-8'))
assert len(prototype['checks'])==7 and not prototype['errors'] and not prototype['layout']
srcpdf=ROOT/'报告/build/实验报告.pdf';assert srcpdf.exists()
reader=PdfReader(srcpdf);text='\n'.join(p.extract_text() or '' for p in reader.pages)
for key in ['项目概况','模块划分','类图','状态图','时序图','UI','AI','HREV-004']:
    assert key in text,key
assert state['stage'] in ''.join((reader.pages[0].extract_text() or '').split())
assert '待本人最终审查' not in (reader.pages[0].extract_text() or '')
image_count=sum(len(p.images) for p in reader.pages)
assert image_count==40,image_count
assert all((p.extract_text() or '').strip() or len(p.images) for p in reader.pages)
log=(ROOT/'报告/build/实验报告.log').read_text(encoding='utf-8',errors='replace')
assert not re.search(r'Overfull|Missing character|undefined references|Rerun to get',log)
qa=json.loads((ROOT/'过程记录/最终版式核对.json').read_text(encoding='utf-8'))
assert qa['visual_review_passed'] and qa['pdf_sha256']==sha(srcpdf.read_bytes()),'PDF修改后需重新核对排版'
repo=ROOT.parent
expected_tags={'lab1-ai-draft':'cb366d6a57a2ea7fc2088f27f3ff931ccbee1207','lab1-final':'ad83340e2cab6b91488b7a5732da7141c9088e41'}
for tag,expected in expected_tags.items():
    actual=subprocess.check_output(['git','-C',str(repo),'rev-parse',f'{tag}^{{commit}}'],text=True).strip();assert actual==expected
mainpdf=ROOT/'报告/实验报告.pdf';shutil.copy2(srcpdf,mainpdf)
out=WORKSPACE/'output/lab2';out.mkdir(parents=True,exist_ok=True)
outer='实验2_241820015_万连勇';archive=out/(outer+'.zip')
previous=None
if archive.exists():
    old_hash=sha(archive.read_bytes());backup=out/'历史版本'/(outer+'_打包前_'+old_hash[:12]+'.zip');backup.parent.mkdir(exist_ok=True)
    if backup.exists():assert sha(backup.read_bytes())==old_hash
    else:shutil.copy2(archive,backup)
    previous={'path':str(backup),'sha256':old_hash}
# Keep source/image pairs explicit; no JSON, prototype, build files or process records in the submission archive.
files=[(mainpdf,'实验报告.pdf')]+[(p,'UML/'+p.name) for p in sorted((ROOT/'UML').glob('*')) if p.suffix in ['.puml','.png']]+[(p,'UI界面/'+p.name) for p in uis]
manifest=[]
with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED,compresslevel=6) as z:
    for p,name in files:
        data=p.read_bytes();z.write(p,outer+'/'+name);manifest.append({'path':outer+'/'+name,'sha256':sha(data),'bytes':len(data)})
with zipfile.ZipFile(archive) as z:
    assert z.testzip() is None and len(z.namelist())==52
    assert all(sha(z.read(m['path']))==m['sha256'] for m in manifest)
head=subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
status=subprocess.check_output(['git','-C',str(repo),'-c','core.quotepath=false','status','--short','--','lab2'],text=True,encoding='utf-8').strip()
result={'date':state['date'],'stage':state['stage'],'requirements':len(ids),'modules':len(covered),'uml_types':kindcounts,'uml_png':len(pumls),'ui_png':len(uis),'editable_boards':len(boards),'pdf_pages':len(reader.pages),'pdf_image_instances':image_count,'prototype_checks':prototype['checks'],'prototype_checks_original_date':prototype['date'],'zip':str(archive),'zip_file_count':len(files),'zip_sha256':sha(archive.read_bytes()),'previous_archive':previous,'lab1_tags_unchanged':True,'git_head_at_check':head,'pending_lab2_changes':bool(status),'human_review':state['review_mode'],'review_source':state['review_source'],'git_actions':'由本人保存最终提交并推送','validation_scope':'设计覆盖、既有原型检查、PDF版式与ZIP逐文件一致性；非后端验收','files':manifest}
(ROOT/'过程记录/交付核对.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
done=f'''# 实验二最终材料清单

日期：{state['date']}。版本：**{state['stage']}**。

## 已完成的内容

1. 核对实验一固定需求基线，建立40条需求的模块、UML、UI与质量设计追踪，覆盖11个逻辑模块。
2. 完成模块化单体、分层、应用接口、实体/表关系、唯一约束、容量守恒、事务/幂等、敏感字段及历史保存设计。
3. 绘制六种UML共11张：1组件图、2类图、1部署图、2用例图、1状态图、4时序图；全部保留puml与PNG。
4. 设计29张UI，覆盖参与者、组织者、检票人员与管理员，以及注册、选座、候补、退票、转赠锁定、离线、异常、统计及审计。
5. 保留HTML/CSS/JS可点击原型、29页可编辑draw.io画板、导出及重建工具。UI不是完整业务软件。
6. 编写{len(reader.pages)}页实验报告，包含架构理由、所有UML、全部29张UI、AI过程/优缺点/修改及工作流反思、实验总结和40条追踪附录。保留LaTeX正文与编译说明，无页眉页脚。
7. 保留AI-001～015实际辅助过程、原始快照及首次图形结果；HREV-001～004按真实会话记录，包括主子订单保留/支付关联修订和后续材料统一保留。
8. 制定性能、安全、可靠性、易用性和关键异常的后续验收计划。
9. 按课程命名和目录生成ZIP，包内仅报告、UML源/图、UI图，共52个文件，逐文件SHA-256与工作目录对应文件一致。

## 已做的检查

- 40条需求、11模块、六种UML覆盖和源图配对检查。
- PlantUML实际渲染成功；29张UI实际导出；29页画板XML可解析且含独立可编辑对象。
- 既有28页与1状态检查无脚本异常/横向溢出，7项原型交互通过，保留原执行日期{prototype['date']}，不冒充本次后台验收。
- PDF逐页渲染并核对布局，{image_count}次图像使用覆盖全部UML/UI；编译无溢出、缺字或未定义引用。
- ZIP可读取、结构正确、52文件内容一致；实验一两个固定标签完整提交编号未改变。

## 文件入口

- 报告：`报告/实验报告.pdf`；编辑：`报告/实验报告.tex`。
- 设计：`设计说明/01～04`；图：`UML/`；界面：`UI界面/`。
- 原型：`UI界面/原型/index.html`；画板：`UI界面/原型/票遇界面设计.drawio`。
- 提交包：`{archive}`。
- 检查证据：`过程记录/最终版式核对.json`、`过程记录/交付核对.json`；辅助过程：`AI使用记录.md`。首次交付包及旧包存于output/lab2/历史版本。

## 最后由本人操作

AI稿10c1e471和支付关联实质修订5af14adb已在Git保存。后续现有材料按HREV-004统一保留；本次定稿报告及记录已整理，最终Git提交/推送与课程网站上传继续由本人操作，命令见README。

本轮检查后的PDF与ZIP一致，历史原包保留。当前未执行后端实现、真实并发/安全/性能/恢复验收或用户测试；原需求中未决参数仍保留待澄清。统一保留未改写为逐项独立审查经历。
'''
(ROOT/'完成清单.md').write_text(done,encoding='utf-8')
print(json.dumps({k:v for k,v in result.items() if k not in ['files','prototype_checks']},ensure_ascii=True,indent=2))
