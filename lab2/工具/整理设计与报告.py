"""Generate editable Lab 2 documentation and LaTeX report, without fabricating a human review."""
from pathlib import Path
import json,re,subprocess
ROOT=Path(__file__).resolve().parents[1]
BASELINE='ad83340e2cab6b91488b7a5732da7141c9088e41'
def write(name,text):
    p=ROOT/name
    state=ROOT/'过程记录/交付状态.json'
    if state.exists() and p.exists() and json.loads(state.read_text(encoding='utf-8')).get('stage')=='人工审查保留版':
        print('Skip reviewed file:',name)
        return
    p.parent.mkdir(parents=True,exist_ok=True);p.write_text(text,encoding='utf-8')
screens=json.loads((ROOT/'UI界面/界面目录.json').read_text(encoding='utf-8'))
screens.append(dict(id='29_locked',title='转赠待接收状态',module='M04/M07',role='参与者',mobile=True,desc='票据锁定时明确禁止退票、核销和再次转赠；撤回后恢复有效状态。',req=['REQ-027','REQ-039']))
uml=json.loads((ROOT/'UML/目录.json').read_text(encoding='utf-8'))
modules=[];reqs=[]
for line in (ROOT/'设计说明/01_需求与模块划分.md').read_text(encoding='utf-8').splitlines():
    if line.startswith('| M'):
        parts=[p.strip() for p in line.strip('|').split('|')];modules.append(parts)
    if re.match(r'\| REQ-\d{3} \|',line):
        parts=[p.strip() for p in line.strip('|').split('|')]
        if len(parts)==5:reqs.append(parts)
assert len(modules)==11 and len(reqs)==40
diagram_map={
1:'01、11',2:'02、03、05',3:'02、03、05',4:'01、04',5:'03、04',6:'01、03',7:'04、08',8:'02、01',9:'02、05',10:'04、07',11:'04、07',12:'07',13:'07',14:'08',15:'07',16:'06、08',17:'06、08',18:'06',19:'05、08',20:'08',21:'03、09',22:'03、11',23:'06',24:'03、05、06',25:'06、10',26:'01、03',27:'05、09',28:'01、05',29:'03',30:'01、04',31:'04、05',32:'01、05',33:'07、11',34:'02、03、11',35:'05、11',36:'08、10、11',37:'02、03',38:'07、09',39:'06',40:'05、10'}
mapping=[]
for p in reqs:
    n=int(p[0][-3:]);ui=[s['id'][:2] for s in screens if p[0] in s['req']]
    mapping.append([p[0],p[1],p[2],diagram_map[n],'、'.join(ui) if ui else '横切设计/验收计划'])

def mdtable(head,rows):
    return '| '+' | '.join(head)+' |\n| '+' | '.join(['---']*len(head))+' |\n'+''.join('| '+' | '.join(row)+' |\n' for row in rows)
kind_note='''| 类别 | 图的名称 | 主要用途与本项目选择 |
|---|---|---|
| 结构性 | 类图 | 类的属性、方法和关联；本项目必画，拆为核心票务和业务记录两张 |
| 结构性 | 对象图 | 某时刻具体对象及链接的快照；可辅助解释某个订单，本次未选 |
| 结构性 | 组件图 | 模块职责和依赖；本次用于11个模块整体架构 |
| 结构性 | 复合结构图 | 一个分类器内部部件、端口和连接；当前无需另画 |
| 结构性 | 部署图 | 运行节点、执行环境和通信；本次表达本地单实例与离线端 |
| 结构性 | 包图 | 包的组织与依赖；当前以组件图及分层文字承接 |
| 结构性 | 剖面图 | 用构造型、标记值、约束扩展UML；本项目无特定领域UML扩展需求 |
| 行为性 | 活动图 | 流程、条件和并行分支；本次交互细节由时序图承接，未另选 |
| 行为性 | 用例图 | 参与者与系统能力、权限边界；本次分参与者和管理端两张 |
| 行为性 | 状态图 | 对象状态、守卫条件及允许转换；本次用于子票单 |
| 交互性 | 通信图 | 对象链接上的编号消息，强调协作网络；本次用时序图强调竞争顺序 |
| 交互性 | 交互概览图 | 多段交互的流程总览；本次用组件图和四段关键时序说明 |
| 交互性 | 时序图/序列图 | 通常为同一种Sequence Diagram的中文名称；本次绘制4张，不重复计数 |
'''
catalog='# UML与界面说明\n\n日期：2026年11月13日。状态：完整AI设计稿，待本人审查。\n\n## 1 图种与选型\n\n共11张图，使用类图、组件图、部署图、用例图、状态图、时序图六种不同UML，覆盖结构、行为、交互三类；时序图和序列图不重复计数。\n\n'+kind_note
catalog+='\n## 2 UML文件目录\n\n'
# The generator stores either an object list or a keyed dictionary; normalize for repeatability.
if isinstance(uml,dict):
    uml=[dict(file=k,**v) if isinstance(v,dict) else dict(file=k,kind=v[0],title=v[1]) for k,v in uml.items()]
uml_files=sorted((ROOT/'UML').glob('*.puml'))
umlrows=[]
for p in uml_files:
    num=p.name[:2];typ='时序图' if num in ['07','08','09','10'] else ('类图' if num in ['04','05'] else ('用例图' if num in ['02','03'] else {'01':'组件图','06':'状态图','11':'部署图'}[num]))
    cat='交互性图' if typ=='时序图' else ('行为性图' if typ in ['用例图','状态图'] else '结构性图')
    umlrows.append([num,typ,cat,p.stem+'.puml / .png'])
catalog+=mdtable(['编号','名称','类别','文件'],umlrows)
catalog+='''
类图使用属性与方法表达封装，实体通过关联和组合协作；不为凑图使用不必要的继承。身份角色通过授权关联表达，避免多重继承把角色兼任和范围授权固化在类层次。主订单组合1～4张子票单；有效占位独立于历史票据，便于既保留历史又以唯一约束防止重复持票。支付、退款、转赠、核销及审计是可追溯记录，不能以当前状态覆盖历史。

2026年11月17日按HREV-002补充05号类图：主订单组合1～4张子票，每条支付流水通过orderId只关联一个主订单，主订单可留存0～多条历史流水。退款关联原支付流水和子票，从而可追溯原订单与支付账户；多条流水不表示重复出票，结果应用仍受订单状态与流水唯一性控制。

组件图强调依赖，不代替全部接口规范；核心状态由M04维护，各用例协调权限、事务和日志。状态图专门描述子票单，转赠锁、候补状态、退款流水状态分别存储。四段时序图分别解释整单原子性、支付/超时与候补、转赠/检票互斥、取消/冻结退款批次，图中BEGIN/COMMIT边界属于设计方案。

## 3 UI工具与交互路径

以diagrams.net原生mxGraph画板格式保存可编辑控件和文字，文件为`UI界面/原型/票遇界面设计.drawio`（29页）。使用HTML/CSS/JavaScript补充可点击原型，通过本机Chrome导出PNG。画板是可编辑交换稿，字体及细节以HTML/PNG主预览为准；没有声称使用Figma或Pixso，也没有把图片导出当作后端实现。

打开`UI界面/原型/index.html`即可预览；移动页底部导航承接参与者操作，管理页左侧菜单便于审查所有界面。菜单刻意展示各角色设计页以便审阅，真实产品入口应按角色隐藏并由服务端校验。每页标注示例角色，资料和二维码均为测试展示。

参与者路径：注册/登录→活动列表→详情/选座→实名整单确认→模拟支付→电子票/订单→退票或转赠。候补独立进入队列，递补后转待支付或免费确认。组织者路径：工作台→编辑/场次配置→提交审核→名单与统计→取消延期申请。管理员路径：审核→权限→取消退款批次→核销纠错→审计。检票路径：在线核验→离线记录→恢复同步/异常复核。

布局采用紫色主操作、绿色有效状态、黄色待处理、红色风险文案，状态同时用文字说明，不只依赖颜色。票据转赠锁定、售罄、权限拒绝、退款失败及离线限制均明确给出后续入口。多观演人页面展示最多4人及混合票种控件；原型支付导航使用默认1张测试单，尚未构建完整购物车。

## 4 全部界面与功能

'''
catalog+=mdtable(['界面','模块/角色','功能与说明','需求'],[[s['id'][:2]+' '+s['title'],s['module']+' / '+s['role'],s['desc'],'、'.join(s['req'])] for s in screens])
catalog+='\n## 5 逐条追踪矩阵\n\n表中UI编号表示设计入口，不代表质量指标已经验收。无独立页面的非功能需求在架构与质量计划中落实。\n\n'+mdtable(['需求','名称','主责','UML编号','UI编号/落实方式'],mapping)
catalog+='''
## 6 设计级检查结论与限制

40条需求均建立映射，11个模块均有界面入口；11份PlantUML源文件已成功渲染，29张界面图已导出。原型自动检查覆盖28个页面和1个状态画面，未发现脚本异常或横向溢出；通过7项导航/状态演示。检查范围不包括后端幂等、并发库存、真实支付、实名、安全性、故障恢复或性能指标，以上均为后续实现验收项目。

关键待澄清项沿用01文档第6节，不以AI建议升级为业务确认。人工意见及个人使用体验需由本人最终审查后如实补充。
'''
write('设计说明/03_UML与界面说明.md',catalog)

quality='''# 质量验证与后续验收计划

日期：2026年11月13日。此处为设计阶段的验证方案，不是后端验收结果。

## 1 已完成的设计检查

- 需求追踪：40个唯一需求编号均映射到模块、UML与UI或质量设计。
- 图形：11个puml成功渲染，六种UML、三类均覆盖；源文件及PNG配对保存。
- 界面：29张PNG、29页可编辑draw.io画板；原型页面无脚本异常和横向溢出；7项交互演示通过，原始结果见过程记录/原型自动检查.json。
- 只核对设计与原型，未声称后端、数据库并发或性能已经通过。

## 2 REQ-033 性能验收

环境：8核酷睿/锐龙、16GB、SSD、Windows11/macOS14，本地单实例后端与MySQL，经localhost访问。基准数据至少100活动×2场次×3票种、10000报名记录、1000用户。正式测试前100次预热不计样本，准备足量合法票和库存覆盖真实下单/核销，不只测试快速拒绝。

| 接口 | 发出速率 | 每轮请求数 | 三轮平均耗时均值 | 三轮最近秩P99均值 |
|---|---|---|---|---|
| 活动列表 | 50 QPS | 1000 | ≤500ms | ≤1000ms |
| 活动详情 | 50 QPS | 1000 | ≤800ms | ≤1500ms |
| 下单购票 | 20 QPS | 500 | ≤1500ms | ≤3000ms |
| 检票核销 | 30 QPS | 800 | ≤500ms | ≤1000ms |

每组连续3轮，每轮升序取ceil(0.99N)位置的样本为P99，再对三轮相应指标取均值，不合并样本重算。QPS记录实际每秒发出数，不换算并发用户。全部正式请求成功率必须100%；技术异常、连接超时、>3000ms、一致性错误、超卖或重复成功下单计失败，失败样本不删除。恰好3000ms仍受各组平均/P99约束；正确售罄、幂等返回和重复报名拦截属于业务成功。结束后核对订单、子票、占位、容量、凭证及日志一致性。

## 3 关键业务场景

| 对象 | 输入/竞争 | 预期核对 |
|---|---|---|
| 整单 | 4张跨票种中1张冲突；最后1座多人竞争 | 整单失败无部分占位；最多1条有效占位 |
| 幂等 | 同请求并发、同流水重复、相同请求不同载荷 | 原结果绑定原调用者；不新增、不重复扣位 |
| 支付超时 | 超时释放与付款结果交错、通知延迟 | 以当前状态和付款事实判定；已关闭不复活；15分钟边界待确认 |
| 候补 | 退款释放时普通下单同时抢位；跨票种排队 | 同票种队列优先、不跨票种；成功清理同场其他候补 |
| 转赠 | 接收、检票、退款同时发生；原路返还 | 锁定禁止；原订单不变、新旧凭证原子切换；不重置次数 |
| 取消 | 在线操作与批次、离线同步、退款重试交错 | 取消标志立即拒绝资格；历史保留；重试不改冻结值/不重复支付 |
| 核销纠错 | 重复设备事件、迟到上传、误操作审批 | 去重且保留事实；正常迟到可纠正缺席；取消票不复活 |
| 审计 | 写入失败、业务回滚、查询他人范围 | 关键审计失败业务不成功；不能编辑删除；仅管理员查询 |

## 4 REQ-034～038

越权测试：四类角色构造允许、拒绝、篡改ID及旧页面请求；约定越权100%拒绝，业务数据不变且安全日志可查。加密保护：检查数据库原值、接口、页面、导出、日志以及生产HTTPS，组织者脱敏、检票端无证件/电话，日志无完整凭证。

恢复：按原需求的三类故障注入，重启后30秒恢复，并核对无已完成数据丢失与一致性破坏；不以一次原型演示证明年度99.9%目标。易用性：按REQ-037招募首次用户，核对购票核心4步、参与者至少4/5在3分钟内、组织者至少3/5在8分钟内；未完成者平均耗时口径待确认。反馈：核心操作3秒内呈现服务端业务反馈，加载和处理中不得冒充成功。

## 5 人工审查后再固化

针对原始待澄清项、场次锁性能、取消批次实时资格、身份HMAC与密钥管理、离线资料策略、界面工具与后续实现成本形成实际意见，修改同一源文件并提交Git。当前没有任何伪造的人测或人工批准结论。
'''
write('设计说明/04_质量验证计划.md',quality)

# Editable LaTeX authoring.
def tex(s):
    return ''.join({'\\':r'\textbackslash{}','&':r'\&','%':r'\%','$':r'\$','#':r'\#','_':r'\_','{':r'\{','}':r'\}','~':r'\textasciitilde{}','^':r'\textasciicircum{}'}.get(c,c) for c in str(s))
def table(head,rows,widths=None,size='small'):
    spec=widths or ('l'*(len(head)-1)+'X')
    out='\\begin{'+size+'}\n\\noindent\\begin{tabularx}{\\linewidth}{'+spec+'}\n\\toprule\n'+' & '.join(map(tex,head))+r' \\ \midrule'+'\n'
    out+='\n'.join(' & '.join(map(tex,r))+r' \\' for r in rows)
    return out+'\n\\bottomrule\n\\end{tabularx}\n\\end{'+size+'}\\par\\smallskip\n'
def image(name,width=r'\linewidth',height=r'0.74\textheight'):
    return r'\begin{center}\includegraphics[width='+width+',height='+height+r',keepaspectratio]{\detokenize{'+name+r'}}\end{center}'+'\n'
def sec(title):return '\n\\section{'+tex(title)+'}\n'
def sub(title):return '\n\\subsection{'+tex(title)+'}\n'
def para(s):return tex(s)+'\n\n'
def page():return '\n\\clearpage\n'
preamble=r'''\documentclass[UTF8,zihao=-4,fontset=windows]{ctexart}
\usepackage[a4paper,margin=21mm,headheight=0pt,headsep=0pt,footskip=0pt]{geometry}
\usepackage{graphicx,booktabs,tabularx,array,longtable,xcolor,pdflscape}
\usepackage[unicode,colorlinks=true,linkcolor=black,urlcolor=blue]{hyperref}
\setCJKmainfont{Microsoft YaHei}
\setCJKsansfont{Microsoft YaHei}
\setmainfont{Times New Roman}
\definecolor{brand}{HTML}{4F46E5}
\ctexset{section={format=\Large\bfseries\color{brand}},subsection={format=\large\bfseries}}
\pagestyle{empty}
\setlength{\parindent}{2em}
\setlength{\parskip}{4pt}
\renewcommand{\arraystretch}{1.28}
\setlength{\tabcolsep}{5pt}
\hypersetup{pdftitle={实验二 软件设计与建模：活动票务与报名系统},pdfauthor={万连勇 241820015},pdfsubject={完整AI设计稿，待本人最终审查}}
\begin{document}
\begin{titlepage}
\centering\vspace*{25mm}
{\small SOFTWARE ENGINEERING · LAB 02\par}
\vspace{12mm}
{\Huge\bfseries 实验二\par}\vspace{5mm}
{\LARGE 软件设计与建模\par}\vspace{13mm}
{\Large\color{brand} 活动票务与报名系统\par}
\vspace{22mm}
\begin{tabular}{rl}
姓名：&万连勇\\[3mm]
学号：&241820015\\[3mm]
需求访谈对象：&桂鑫铭\\[3mm]
设计整理日期：&2026年11月13日\\[3mm]
版本：&完整AI设计稿，待本人最终审查
\end{tabular}
\vfill
\begin{minipage}{0.86\linewidth}\small
本文依据实验一最终需求进行设计，提供11个逻辑模块、六种UML、29张界面图及可编辑源文件。当前完成设计级核对与交互原型检查，尚未完成真实后端实现及其验收；人工思考、修改和Git记录由本人审查后据实补充。
\end{minipage}
\end{titlepage}
\setcounter{tocdepth}{1}
\pagenumbering{Roman}\tableofcontents\clearpage\pagenumbering{arabic}
'''
body=sec('项目概况与主要功能')
body+=sub('问题、目标与范围')+para('本项目面向活动组织与票务报名，解决活动发布、名额争抢、实名重复报名、候补递补及入场核验之间规则分散、状态不一致的问题。系统同时支持免费报名与收费票务，目标是使参与者获得清晰的报名结果，使组织者可维护活动和统计名单，使检票人员按范围核验，使管理员完成审核、授权、异常处理和追溯。')
body+=para('范围包括活动—场次—票种—分区座位、多人整单报名、模拟支付、15分钟占位、候补、退票、转赠、在线与离线检票、缺席纠错、取消延期、通知、导出统计和审计。当前实验只交付设计与界面原型，不实现生产软件。支付、退款、微信登录和订阅推送按实验一约定模拟；不增加真实资金渠道或身份认证服务。')
body+=sub('需求依据与版本')+para('需求基线为公开仓库software_project的lab1-final标签，共40条需求：32条功能需求、6条非功能需求、2条约束。沿用已确认业务规则，基线中仍待细化的内容保持待澄清，不因AI提出设计建议而自动变为甲方确认。')
body+=r'\noindent 仓库：\url{https://github.com/wly-nju/software_project}\par'+'\n'
body+=r'\noindent 需求基线提交：\texttt{'+BASELINE+r'}\par'+'\n'
body+=para('实验二工作开始提交为e7d1c0f。报告生成时完整设计稿尚未提交，当前不虚填实验二最终提交编号；提交后可在版本记录中补充。')
body+=sub('角色与权限')+table(['角色','允许操作与边界'],[
['参与者','公开查询、实名报名、本人订单/候补/通知、合法取消退票和转赠；不能管理他人记录。'],
['组织者','仅管理授权活动，编辑、申请审核/取消/延期、名单导出和统计、误核销更正申请；不能直接批准取消或设置管理员例外比例。'],
['检票人员','仅核验授权场次，离线记录及恢复同步；不展示身份证和电话，不提供批量导出。'],
['平台管理员','活动审批、授权、取消及退款批次、纠错复核、审计查询；管理员身份不能兼任普通身份。']],'p{24mm}X')
body+=page()+sec('模块划分与设计取舍')
body+=para('采用11个逻辑模块表达职责。它们运行于同一后端应用，模块边界用于组织类、接口和规则，不等同于11个独立服务。权限、安全和审计贯穿所有受保护操作。')
body+=table(['模块','主要职责'],[[m[0],m[1]] for m in modules],'p{47mm}X')
body+=sub('为何将票据状态集中维护')+para('M04负责订单、子票单、有效占位与当前凭证，M05、M06、M07和M08通过应用用例发起受控状态转换。退款模块不能绕过核销状态，转赠模块不能独立改持票人后遗漏凭证，检票端不能只相信旧二维码。这样的组织方式减少跨模块分别更新同一资格导致的冲突。')
body+=para('M02维护活动与容量配置，M06协调变更造成的票务后果。M09通知与M11审计分开：通知面向用户，审计面向追溯；关键审计失败时业务回滚，通知在业务提交后处理，不因通知迟到延长支付期限。M10统一汇总口径，避免列表、订单和报表分别定义库存。')
body+=page()+sec('整体架构与数据设计')
body+=sub('分层与部署选择')+para('采用模块化单体与单个MySQL数据库。界面层处理输入与反馈；应用层校验权限、组织用例和短事务；领域层通过实体与服务维护不变量；基础设施层提供持久化、模拟适配器、加密及离线缓存。课程原型共享占位和票据状态，本地事务比引入分布式服务更便于明确原子性和恢复边界。后端框架可在实现阶段选择。')
body+=para('所有影响同场次资格的事务先锁场次，再按稳定顺序锁票种、订单和票据。此设计用部分并发度换取清晰的一致性边界，是否满足目标QPS须实测；若锁等待成为瓶颈再依据结果缩小锁粒度。模拟支付和退款调用不持有数据库事务，结果返回后另开短事务应用。')
body+=para('组件图展示主要依赖与调用方向，应用用例入口协调权限、审计和提交。关键业务与审计、待通知事件同事务提交，M09在提交后发送站内消息和模拟推送。数据访问通过仓储与工作单元组织，界面不直接修改数据库。')
body+=r'\begin{landscape}'+sub('组件图：11个模块与主要交互')+image('../UML/01_组件图.png',height=r'0.75\textheight')+r'\end{landscape}'+'\n'
body+=r'\begin{landscape}'+sub('类图：核心票务领域')+image('../UML/04_类图_核心票务.png',height=r'0.75\textheight')+para('Event组合Session，Session组合TicketType与SessionSeat；Order组合1～4张Ticket。Ticket引用当前实名身份、当前持票人及价格规则快照，以ActiveClaim表达当前占位，以Credential表达不可复用的历史凭证版本。TicketService组织创建、支付、超时及受控状态转换。')+r'\end{landscape}'+'\n'
body+=r'\begin{landscape}'+sub('类图：身份授权与可追溯记录')+image('../UML/05_类图_身份与业务记录.png',height=r'0.69\textheight')+para('角色采用RoleGrant关联用户与业务范围，避免用继承固化角色兼任。主订单组合1～4张子票，每条Payment通过orderId只归属一个主订单；主订单可留存多条历史流水，结果仍由当前订单状态和流水唯一性控制，只应用一次。退款关联原支付流水、子票及可选批次，可追溯原账户；转赠、核销、纠错、通知和审计分别留存，当前票据失效不覆盖曾经检票、曾经转赠等事实。')+r'\end{landscape}'+'\n'
body+=sub('存储关联、唯一约束与历史')
body+=table(['对象','关键约束与同步规则'],[
['账号与身份','账号唯一；证件和电话加密存储。规范化身份HMAC键用于同身份证跨账号唯一校验，密钥与数据库分开。'],
['主单与子票','请求号唯一并绑定调用者、载荷；成交价格与规则保存快照；同一主单只含一个场次，最多4张。'],
['有效占位','唯一(场次,身份键)、唯一(场次,非空座位)、每票至多一条。历史票可保留相同身份，不能用永久唯一历史索引阻止重报。'],
['凭证与转赠','凭证摘要唯一、每票最多一个当前有效凭证；旧凭证永久失效。待接收申请最多一条，向外成功一次，返还不重置次数。'],
['队列与流水','有效候补(身份,场次,票种)唯一，服务端序号持久化；支付流水、退款键和设备事件号分别唯一。'],
['当前与历史','状态、占位、持票人及新旧凭证同步更新；保留原订单、当前票据、退款流水、核销事实、更正与审计关联。']],'p{27mm}X')
body+=para('金额采用精确十进制与币种，不采用二进制浮点；具体舍入策略仍待确认。数据库事务或唯一约束失败时整单回滚，不能只依赖按钮防重复。敏感字段不能由前端遮挡代替数据库保护；日志不保存完整证件、电话、凭证或密钥。')
body+=sub('容量守恒与统计')+para('按子票单计数，总容量C＝有效报名E＋待支付L＋退票中R＋尚未分配U。E包含已报名、已检票和已缺席；候补和开售提醒不占位。示例100＝80＋10＋5＋5。U不是必然允许直接购买的库存，还受候补优先、停售及取消限制。容量不能调至E＋L＋R以下，已占座位不能移除。')
body+=page()+sec('角色用例与状态约束')
body+=sub('用例图：参与者与管理边界')
body+=r'\noindent\begin{minipage}[t]{0.54\linewidth}\vspace{0pt}'+image('../UML/02_用例图_参与者.png',height=r'0.55\textheight')+r'\end{minipage}\hfill\begin{minipage}[t]{0.43\linewidth}\vspace{0pt}'+image('../UML/03_用例图_管理与检票.png',height=r'0.55\textheight')+r'\end{minipage}'+'\n'
body+=para('参与者继承访客公开浏览能力；报名包含实名、库存和时段校验。管理员、组织者与检票人员的入口按权限分开，组织者提交申请，管理员审批和处理例外。超时、递补和缺席由系统自动规则执行，不虚构一个人工“系统用户”替代业务权限。')
body+=page()+sub('状态图：子票单与受控例外')+image('../UML/06_状态图_子票单.png',height=r'0.69\textheight')
body+=para('收费票创建待支付，免费票直接已报名。允许待支付→已报名/已取消，已报名→已检票/已缺席/退票中/合法取消，退票中→已退票或活动正常时失败恢复已报名；取消场次使相关资格失效。已退票、已取消和取消场次失效不得普通复活。经审批误操作更正与合法离线迟到是明确例外，不能绕过检票时段或取消状态。转赠待接收是正交锁，不新增票据生命周期状态。')
body+=page()+sec('关键业务交互与冲突处理')
seqs=[
('07_时序图_整单下单与支付','整单创建、幂等与支付','同场次最多4张可跨票种，所有观演人和座位一起校验；任一项冲突整单失败。相同请求返回原订单，支付流水只生效一次。区分实际付款时间与通知到达；已关闭释放后收到支付结果只进入异常退款，不恢复票据。'),
('08_时序图_超时与候补','超时释放与候补优先','普通收费和收费递补均保留15分钟支付期，报名截止不缩短原期限。释放与同场同票种有效候补递补在协调事务内处理，防止普通下单插队；不跨票种，成功后清理同场其他候补。具体候补选座算法和恰好15分钟竞态仍待确认。'),
('09_时序图_转赠与检票竞争','转赠锁定、实名与凭证替换','转赠只允许已支付、有效、未检票且场次开启的票。期限取发起24小时与开演前30分钟较早者；截止后不能发起或接收。待接收锁定核销、退票及再次转赠；接收方实名且同场无有效占位。成功时持票人、身份占位、历史和凭证一起变更；向外一次，仅能转回原购票人，原订单和容量不变。'),
('10_时序图_取消与退款批次','取消标志与冻结退款批次','先提交取消标志，立即拒绝下单、递补、核销和转赠，再幂等处理关联记录及退款。进行中因主办方取消已检票付费默认全退，管理员执行前可附理由设0%～100%，启动后冻结；重试沿用原键、比例和金额。已结束后取消的已检票/已缺席不退款；所有退款回原支付账户，失败不恢复票据。')]
for i,(f,title,desc) in enumerate(seqs):
    if i:body+=page()
    body+=sub('时序图：'+title)+image('../UML/'+f+'.png',height=r'0.75\textheight')+para(desc)
body+=page()+sec('部署与质量设计')
body+=sub('部署图：本地单实例与离线端')+image('../UML/11_部署图.png',height=r'0.47\textheight')
body+=para('在线端经本地HTTP调用单实例后端和MySQL，生产及小程序环境按需求使用HTTPS。检票端可有离线缓存和设备事件队列；断网无法实时获知撤权、取消、转赠或其他设备核销，界面明确提示风险。联网后按设备事件号去重、核对当前状态，冲突交管理员复核，取消票据不因上传恢复资格。离线资料下载、有效期和清除策略保持待细化。')
body+=sub('性能计划与判定')+table(['接口','QPS/每轮','平均ms','P99 ms'],[['列表','50 / 1000','≤500','≤1000'],['详情','50 / 1000','≤800','≤1500'],['下单','20 / 500','≤1500','≤3000'],['核销','30 / 800','≤500','≤1000']],'Xrrr')
body+=para('沿用8核、16GB、SSD、Windows11/macOS14、本地单实例与MySQL；不少于100活动×2场次×3票种、10000报名、1000用户。预热100次，每组三轮；每轮P99取第ceil(0.99N)个最近秩样本，再求三轮指标均值。保留失败样本，全部正式请求成功率100%，技术错误/超时/>3000ms/一致性错误计失败；正确业务拒绝及幂等返回算成功。需覆盖真实成功路径并核对数据库，不以快速拒绝冒充下单性能。')
body+=page()+sub('安全、恢复、易用性与反馈')+table(['需求','设计与后续验收'],[
['REQ-034/035','逐用例鉴权与归属过滤，约定越权100%拒绝且业务不变；数据库密文、最少字段、导出与日志脱敏，生产HTTPS。'],
['REQ-036','请求、流水、设备事件及任务幂等，重启恢复未完成任务；按三类故障注入验证30秒恢复和数据一致性，不把99.9%年度目标说成已实测。'],
['REQ-037','购票核心4步；首次用户至少4/5在3分钟内完成，组织者至少3/5在8分钟内完成。未完成者平均耗时口径仍待确认。'],
['REQ-038','核心操作3秒内显示服务端业务反馈；本地加载、处理中与成功分别表达，不能凭原型提示声称接口已经受理。'],
['REQ-032/039','关键日志与业务同事务；状态转换受控、历史保留、日志不可编辑删除；权限撤销、取消和转赠竞争需后端验证。']],'p{31mm}X')
body+=sub('重点验收场景与当前限制')+para('后续实现应覆盖最后名额竞争、多人整单中一张冲突、同请求/流水重试、支付超时竞争、候补优先、普通退票失败恢复、取消时退款失败、转赠与核销互斥、离线重复与迟到、纠错审批、审计故障回滚以及容量守恒。当前只有设计级检查和原型交互检查，没有真实后端测试、性能结果或人测数据。')
body+=para('沿用基线待澄清项：密码和账号找回、输入上限、过期发布计划、混合取消状态聚合、重复提醒计数、模拟失败/取消支付后的政策、15分钟精确端点、金额舍入、候补选座、检票结束端点、离线缓存策略、延期退票截止/已检票适用范围、通知重试与接收对象、导出格式/上限及易用性未完成样本口径。实现前应确认，不由AI写成既定业务。')
body+=page()+sec('UI界面与功能说明')
body+=sub('工具、信息架构与视觉规则')+para('UI以diagrams.net可编辑mxGraph格式组织29页画板，文字、容器和控件可分别编辑；HTML/CSS/JavaScript提供交互补充，本机Chrome导出PNG。源文件与原型均保留，未使用或冒称Figma/Pixso。PNG为主预览，draw.io交换稿打开后的字体与细节可能需要微调。')
body+=para('参与者使用移动布局，底部导航连接活动、票夹、候补和我的；组织者与管理员使用侧栏工作台，检票端采用大反馈区。紫色表示主操作、绿色表示有效、黄色表示待处理、红色表示风险，同时提供文字状态。菜单展示各角色页面便于审阅，真实权限须在入口和服务端落实。')
body+=para('购票路径为票种数量→观演人→确认信息→提交支付；注册、首次登录、浏览和支付渠道确认不混入核心4步口径。转赠锁定、离线核验风险、售罄、处理中、403和取消退款失败均有独立反馈。资料为测试数据，二维码是不可核销的装饰示例。多人混合票种控件可演示计价，支付导航使用默认单张测试订单。')
body+=table(['模块','界面编号'],[[f'M{i:02}', '、'.join(s['id'][:2] for s in screens if f'M{i:02}' in s['module'].split('/'))] for i in range(1,12)],'lX')
body+=para('下列画面逐页说明全部29张UI。移动页每组2张，管理页每页1张并采用横向版面，优先保证文字可读；独立PNG可放大查看，完整需求映射见附录与设计说明。原型行为不等于后端真实执行。')
mobile=[s for s in screens if s['mobile']]
desktop=[s for s in screens if not s['mobile']]
def filename(s):
    if s['id']=='29_locked':return '../UI界面/29_转赠待接收状态.png'
    return '../UI界面/'+s['id']+'_'+s['title']+'.png'
for j in range(0,len(mobile),2):
    group=mobile[j:j+2];body+=page()+sub('移动界面：'+' / '.join(s['id'][:2] for s in group))
    for k,s in enumerate(group):
        if k:body+=r'\hfill'+'\n'
        body+=(r'\noindent' if k==0 else '')+r'\begin{minipage}[t]{0.48\linewidth}\vspace{0pt}\centering'+image(filename(s),height=r'0.72\textheight')+r'{\small\bfseries '+tex(s['id'][:2]+' '+s['title'])+r'}\par\end{minipage}'+'\n'
    body+='\n'+r'\vspace{4mm}'+'\n'
    for s in group:body+=r'\noindent\textbf{'+tex(s['id'][:2]+' '+s['module'])+r'}：'+tex(s['desc'])+r'\par'+'\n'
for s in desktop:
    body+=page()+r'\begin{landscape}'+sub('管理界面：'+s['id'][:2]+' '+s['title'])
    body+=image(filename(s),width=r'0.98\linewidth',height=r'0.77\textheight')
    body+=r'\noindent\textbf{'+tex(s['module']+' / '+s['role'])+r'}：'+tex(s['desc'])+r'\par\end{landscape}'+'\n'
body+=page()+sec('AI辅助使用过程与修改优化')
body+=para('本章按实际辅助工作记录。工具为Codex桌面端，本轮未获得可核验的具体模型版本，因此不沿用实验一型号。输入为实验一lab1-final需求、最新版实验二任务书、现有模块初稿及本轮“先完成所有内容，再由本人审查”的指令。AI产生的思路、检查及修改在此明确标识，尚未由本人作出最终取舍。')
airows=[
['AI-001','需求映射','11模块与40条追踪初稿。优点：覆盖清晰；局限：尚无事务/界面证据。保留11月11日原始快照，本轮继续细化。'],
['AI-002','架构数据','模块化单体、类与关联、唯一约束、场次锁、短事务、取消标志与批次。优点：一致性边界可核对；局限：锁性能与密钥/缓存策略待验证。'],
['AI-003','PlantUML','生成11张六种图并实际渲染。初始时序换行过密，调大消息宽度；业务类图缩短注释换行。保留首次图形结果用于比较。'],
['AI-004','UI设计','移动/管理/检票布局与29张画面。补充独立注册、组织者取消延期申请，避免普通用户进入管理员操作；补多人混合票种控件、转赠锁定状态和无浮层截图。'],
['AI-005','报告整理','汇总架构理由、数据状态、全部UML/UI和本章，保留LaTeX。优点：便于图文追踪；局限：版式和个人体验仍需核对，不能制造人工评价。'],
['AI-006','设计核查','源文件配对、40条追踪、11模块覆盖、原型7项检查、PDF渲染与打包。只形成设计级证据，不宣称并发/安全/性能验收通过。']]
body+=table(['记录','场景','结果、优缺点与优化'],airows,'p{17mm}p{22mm}X')
body+=page()+sub('AI自检中实际发现并修改的内容')
body+=table(['原稿问题','修改与原因'],[
['时序图消息过度折行','将PlantUML消息宽度由50调整为260，降低图高，增加报告可读性；不改变业务内容。'],
['首次登录缺独立注册页','增加普通账号注册，禁止公开自行取得管理员身份，密码策略待确认。'],
['组织者工作台指向管理员取消处理','增加组织者取消/延期申请页，工作台指向申请入口；执行取消及例外比例仍在管理员页。'],
['单人确认示例不足以展示多人混票','补4人选择和各自票种、动态计价控件；明确支付演示用默认1张，不把原型当完整购物车。'],
['转赠状态截图残留提示浮层','保留稳定的锁定票据画面，便于检查禁止退票/核销的状态文案。']],'p{45mm}X')
body+=para('上述修改为AI对自己输出的核对和优化，不计作本人已完成的人工审查。本人应结合原始需求、课程范围和后续实现能力，判断是否接受集中状态维护、场次锁、离线风险提示与管理流程，记录真实的保留或修改理由，并用Git保留前后差异。原始快照、设计源文件及检查结果在工作目录中保留。')
body+=sub('已开展的人工审查与局部修订')
body+=para('2026年11月13日本人对范围与角色权限摘要反馈“基本正确”，按HREV-001保留。2026年11月17日本人明确表示“可以保留主订单和子订单的结构，并描绘出支付与订单的关联”，形成HREV-002。AI此前核对发现接口已包含订单号，但05号类图及数据说明未明确表达支付归属；本人采纳这项补充，由AI修改源文件并同步图文。')
body+=para('本次保留一个主订单组合1～4张子票的结构，增加Payment.orderId及Order与Payment的关联，明确每条流水只属于一个订单、主订单可以保留多条历史流水。历史数量不代表可重复出票，结果仍需按订单当前状态及流水唯一性处理。这落实REQ-013和REQ-031的订单支付核对与追溯要求。原AI稿对照提交为10c1e471049ea09faf5c4a46a4e503036fcce7e1，该轮修订已保存为提交5af14adb0362815e7c63e83cac9b45109fd22e45。HREV-002意见仅覆盖主子订单和支付关联，后续审查进展如下。')
body+=para('2026年11月28日本人对单体部署、模块分工及通知表达反馈“都保留，没有问题”，记录为HREV-003，保留一个后端、MySQL和11模块分工。M04统一更新票据资格，M05～M08各自维护业务规则，应用用例协调事务。现有组件图的DB到M09箭头按已提交事件数据流保留，实际由M09提交后读取事件；关键审计仍与业务同事务。本次只记录实际保留意见，状态、异常、界面和质量验收继续审查。')
body+=sub('辅助工具的作用与局限')+para('AI适合将长需求映射成模块、初步列出实体和冲突、生成PlantUML及重复界面骨架，并帮助检查编号和产物配对。局限是图能渲染不代表业务正确，界面可点击不代表接口存在，合理的技术选择也不能替代性能实测。尤其容易把待确认参数补成常识，或把组织者和管理员权限混用，因此需要保留来源和状态。')
body+=sub('可否让人只做检查校对')+para('可建立“冻结需求及未决项→AI生成带编号设计→自动检查覆盖、语法和界面→人检查业务取舍、权限、异常与成本→AI按意见修改→再次检查→Git保存可比版本”的流程。人能减少重复绘图和排版，但不能只做文字校对：目标冲突、风险接受、未决规则和实现成本仍须由人决定。自动检查能帮助定位问题，不能代替客户确认，也不能生成并不存在的人测和人工修改记录。')
body+=page()+sec('实验总结与审查交接')
body+=para('本轮设计的主要难点是票据状态、转赠锁、退款进度和核销历史的关系，以及下单、候补、取消对同一占位的竞争。设计通过独立有效占位、统一票据状态入口、事务与唯一约束、取消标志先行、冻结退款批次以及保留不可覆盖历史加以表达。界面同时暴露锁定、失败和离线风险，避免只呈现顺利流程。')
body+=para('已形成需求追踪、模块与数据设计、11张PlantUML及PNG、29张UI及可编辑画板/交互源文件、质量验收计划和本报告。设计级验证包括源文件实际渲染、页面脚本和横向布局检查、7项原型交互；它们仅说明当前交付可审阅，不能证明实际业务系统满足并发、安全、恢复和性能要求。')
body+=sub('本人最终审查时应完成的事项')
body+=r'\begin{enumerate}'+'\n'
for s in ['阅读40条需求追踪，核对权限、整单、候补、取消退款、转赠与离线检票等关键规则。','决定是否接受11模块边界、模块化单体、统一票据入口、身份键和场次锁设计；未决项继续标注。','在人工审查记录中写实际判断、修改内容和依据，在本章补充自己的使用体验及取舍；正确内容可以保留，不强行制造错误。','先保存完整AI设计稿Git提交，再修改相同源文件并保存人工修订提交；不移动实验一固定标签。','修改后重新导图、导出受影响UI、编译并复核报告，重建提交压缩包，检查最终打包结构。']:
    body+=r'\item '+tex(s)+'\n'
body+=r'\end{enumerate}'+'\n'
body+=sub('资料来源')
body+=r'\begin{itemize}'+'\n'
for s in ['本仓库lab1-final:requirements.md及访谈确认记录。','本仓库lab2/实验2要求.md（用户提供的最新版任务书）。']:
    body+=r'\item '+tex(s)+'\n'
for title,url in [('PlantUML类图官方文档','https://plantuml.com/zh/class-diagram'),('PlantUML组件图官方文档','https://plantuml.com/zh/component-diagram'),('PlantUML时序图官方文档','https://plantuml.com/zh/sequence-diagram')]:
    body+=r'\item '+tex(title)+r'：\url{'+url+'}\n'
body+=r'\end{itemize}'+'\n'
body+=page()+sec('附录：逐条需求与设计追踪')
body+=para('UML编号对应文件名前两位，UI编号对应界面前两位。无独立界面的横切要求见架构和质量设计；本表只表明设计落点。')
body+=r'\begin{small}\begin{longtable}{p{17mm}p{40mm}p{16mm}p{20mm}p{45mm}}\toprule 需求 & 名称 & 主责 & UML & UI/落实方式\\\midrule\endhead'+'\n'
body+='\n'.join(' & '.join(map(tex,r))+r' \\' for r in mapping)
body+=r'\bottomrule\end{longtable}\end{small}'+'\n'+r'\end{document}'+'\n'
write('报告/实验报告.tex',preamble+body)
write('报告/编译说明.md','''# 报告源文件与编译

主文件为`实验报告.tex`，直接修改中文正文即可。图片相对引用`../UML`和`../UI界面`，请一起保留目录。源文件使用UTF-8、XeLaTeX、ctex与Microsoft YaHei字体，连续编译两遍更新目录。PDF没有页眉页脚。

在本目录执行：

```powershell
xelatex -interaction=nonstopmode -halt-on-error -output-directory=build 实验报告.tex
xelatex -interaction=nonstopmode -halt-on-error -output-directory=build 实验报告.tex
Copy-Item -LiteralPath build/实验报告.pdf -Destination 实验报告.pdf
```

运行前创建build目录。若用其他系统，调整ctex的fontset和中文字体。`工具/整理设计与报告.py`可按结构化设计材料重建全文，重新运行会覆盖手工编辑过的tex；人工修改后优先直接编译，保留Git差异。重新导出图片和编译后，再运行打包工具重建ZIP。
''')
write('过程记录/需求设计追踪.json',json.dumps({'date':'2026-11-13','baseline':BASELINE,'requirements':mapping,'modules':len(modules),'uml':len(uml_files),'ui':len(screens),'scope':'设计覆盖检查，不代表后端验收'},ensure_ascii=False,indent=2))
print('Generated 4 design documents, editable LaTeX report and 40-row traceability matrix.')
