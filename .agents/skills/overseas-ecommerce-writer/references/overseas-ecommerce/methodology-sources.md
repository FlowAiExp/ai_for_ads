# 通用编剧的方法来源与迁移边界

## 提炼范围

本方法编写时，逐一读取了来源项目 `.codebuddy/skills` 中26个编剧相关 skill 的方法、流程、诊断或案例索引。只提炼可转用于商品短广告的层面，不复制完整文学流程、案例剧情或参考书原文；并不表示已经研读各来源的全部 references。

本文仅供维护溯源。下述路径和行号以编写时的来源项目为基准，不是当前包内链接，也不要求使用者安装、读取或同步这些文件。来源中的参数、格式和阶段安排不作为当前任务规则；完整方法已在同目录中，实际创作按任务条件与授权执行。

## 全覆盖来源表

行号指本次读取的各 `SKILL.md` 方法区域，后续原技能修改时可能变化。表中“采纳”均表示经过商品广告场景适配，不是原规则无条件照搬。

| 原 skill 与项目内路径 | 相关行号 | 采纳的方法 | 不迁移或需覆写的部分 |
| --- | --- | --- | --- |
| `sw-premise-theme`：`.codebuddy/skills/sw-premise-theme/SKILL.md` | 29–37、77–107、116–129 | 价值与原因、具体需要、焦点、一句话检验 | 错误信念、对抗、顿悟不作展示广告门槛 |
| `sw-truby-anatomy`：`.codebuddy/skills/sw-truby-anatomy/SKILL.md` | 24–30、142–178；边界48、180–189 | 主线与设计原则分开、必要行动、重排合并删增 | 七步、22步、道德对决不强制；“广告也必须七步”不作为本项目规则 |
| `sw-workflow`：`.codebuddy/skills/sw-workflow/SKILL.md` | 16–29、135–170、174–182、210–230 | 阶段交付、决策连续、客户规格优先、自检及语言分离 | 不默认建 story bible，不搬长片或剧集阶段表 |
| `sw-industry-business`：`.codebuddy/skills/sw-industry-business/SKILL.md` | 14–25、30–42、95–101、137–160 | 买家视角、相关性可信性、口语检验、诊断与方案分离 | 改变命运、投稿、经纪和交易规则不适用 |
| `sw-scene-craft`：`.codebuddy/skills/sw-scene-craft/SKILL.md` | 25–49、79–96、115–143 | 意图与行动反应、进出点、具体细节、道具贡献 | “无正负翻转即删”改为信息／观察／表达贡献检验 |
| `sw-story-structure`：`.codebuddy/skills/sw-story-structure/SKILL.md` | 103–149、204–235 | 快速进入、重点展开、承诺兑现、及时收束 | 三幕、BS2、40卡及固定变化次数不强制 |
| `sw-dialogue`：`.codebuddy/skills/sw-dialogue/SKILL.md` | 14–22、41–66、70–106、123–158 | 言语作为行动、具体主动句、声音一致、删重复、读音校验 | 不强制争吵、潜台词或少对白；有效商品说明可以直接说 |
| `sw-japanese-screenwriting`：`.codebuddy/skills/sw-japanese-screenwriting/SKILL.md` | 28–40、74–83、98–104、111–138 | 简洁进入、口语重写、限制促创意、剧本作为共同坐标 | 分钟法则、强制时间跳跃、长期主题后置不照搬 |
| `sw-series-structure`：`.codebuddy/skills/sw-series-structure/SKILL.md` | 129–137、151–170、189–200、247–286 | 观众何时知道什么、兴趣线、核心问题、行动结果 | 出幕、悬崖、多线配比及固定升级次数不适用 |
| `sw-korean-french-screenwriting`：`.codebuddy/skills/sw-korean-french-screenwriting/SKILL.md` | 68–70、100–116、126–143 | 主轴与观众承诺、表演读稿、多视角审读、交接预判 | 危机双螺旋、双反转及特定调研方式不照搬 |
| `sw-format-adaptation`：`.codebuddy/skills/sw-format-adaptation/SKILL.md` | 125–158、175–192、230–240 | 可拍行动、实际秒数、先结构后细节、格式统一 | 遵守实际任务的交付要求，不引入来源项目格式或以页数、中文字数推算其他语言口播 |
| `sw-chinese-opera-qupai`：`.codebuddy/skills/sw-chinese-opera-qupai/SKILL.md` | 33–54、88–111、205–246 | 表达与技术分层检查、先定功能和重点句、表演校验 | 曲牌、宫调、唱权、格律和句格不迁移 |
| `sw-writers-room`：`.codebuddy/skills/sw-writers-room/SKILL.md` | 111–129、192–222 | 修改意见分类、把建议方案还原为问题、修改位置与损失检验 | 不搬团队职级、周排期和彩页制度 |
| `sw-chinese-opera-banqiang`：`.codebuddy/skills/sw-chinese-opera-banqiang/SKILL.md` | 44–68、82–99、130–140、186–205、251–282 | 主线集中、表现与技术布局、重点句、改词联动、保留核心 | 板式、行当、唱段与排场配比不适用 |
| `sw-chinese-opera-banqiang-cases`：`.codebuddy/skills/sw-chinese-opera-banqiang-cases/SKILL.md` | 175–189、201–208 | 适合表演者、换字不换意、重复须增信息、拖跳检验 | 唱段布局、辙口和特定案例不移入广告 |
| `succession-series-writing`：`.codebuddy/skills/succession-series-writing/SKILL.md` | 224–245、249–272 | 单条核心问题、形式容器、行为表达、每拍贡献及备选措辞 | 群像对抗、季形和未解决引擎不适用 |
| `sw-character-conflict`：`.codebuddy/skills/sw-character-conflict/SKILL.md` | 14–49、93–109、139–169 | 意图动机、个性的“怎样做”、动作因果与避免跳跃 | 完整人物弧、强敌、心理原型和成长不强制 |
| `sw-genre-anatomy`：`.codebuddy/skills/sw-genre-anatomy/SKILL.md` | 25–31、58–64、314–374 | 观众承诺、混合元素相容性、弃用理由 | 不按人物缺陷给广告定类型，不补齐类型节拍或强制七步 |
| `sw-american-case-studies`：`.codebuddy/skills/sw-american-case-studies/SKILL.md` | 146–173 | 规则简述、前史减法、颜色纪律、驱动与意义分开 | 不搬原作品剧情、高潮或长片比例；读取方法索引，不虚构流程节 |
| `sw-series-engine-bible`：`.codebuddy/skills/sw-series-engine-bible/SKILL.md` | 248–278 | 研究先行、用动词聚焦、一句话营销检验、内部与外部交付分开 | 百集引擎、人物网、pilot和季弧不适用 |
| `sw-sitcom-comedy`：`.codebuddy/skills/sw-sitcom-comedy/SKILL.md` | 86–117、250–282 | 按需幽默、句尾落点、包袱观察窗口、先修设置再修台词 | 不强制笑点密度、困境机器、三幕或重复笑料 |
| `sw-chinese-series-practice`：`.codebuddy/skills/sw-chinese-series-practice/SKILL.md` | 240–278 | 市场定位、表达重点迁移、当下动作开场、交付节点 | 集数、字数、跨集悬念及长剧流程不适用 |
| `sw-series-case-studies`：`.codebuddy/skills/sw-series-case-studies/SKILL.md` | 266–291 | 可数信息、复现物件、约束促创意、信息事件 | 不搬群像网格、季模板及跨集伏笔；只用方法索引 |
| `ozu-screenplay-style`：`.codebuddy/skills/ozu-screenplay-style/SKILL.md` | 18–30、56–61、87–89、120–127、296–322 | 小物件意义递进、自然反应、媒介容量意识 | 重大事件画外、空镜和一次独白不作为默认；商品关键过程需可见 |
| `chekhov-dramaturgy`：`.codebuddy/skills/chekhov-dramaturgy/SKILL.md` | 18–30、58–61、75–88、296–326 | 先设计统一情调、日常行动、物件与语言回响、压缩 | 不搬四幕、答非所问、预告不兑现或三层结尾 |
| `sw-chinese-opera-qupai-cases`：`.codebuddy/skills/sw-chinese-opera-qupai-cases/SKILL.md` | 216–267 | 重复推进、重要信息分批、功能性装置与具体本事 | 曲牌、套式、唱权和跨出呼应不适用；只用方法索引 |

## 历史项目来源与独立提炼

以下仅记录方法形成的历史资料，不是当前工作顺序或必须读取的输入：

- `for_c_pe/pe/v1/电商直播分镜元提示词_专业导演详版.md`：具体动作、反应、摄影、声音与配时的专业细度来源；不迁移输入默认值或固定输出。
- `for_c_pe/pe/v3/01_电商直播分镜元提示词_编剧构思与需求融合_高密度口播.md`：需求功能分层、共同展示任务、完整事件台词、详细交接与创意保真。
- `for_c_pe/pe/v3/02_电商直播分镜元提示词_导演执行精修_高密度口播.md`：原始依据与交接内容共同约束、局部精修及创意返修边界。
- `for_c_pe/pe/v4/01_商品理解元提示词.md`：客户重点、事实与声明及未知的区分、真实版本和行为边界；不要求当前输入采用其固定中文结构。
- `for_c_pe/pe/v4/02_海外电商带货编剧元提示词.md`：参考改编与详细交接的业务应用来源；不迁移其参数、字段、编号、默认值或状态协议。

价值链、商品信息节拍、用途收束差异与完整交接是针对商品广告综合提炼的方法，不冒充方法书原话、平台规则、实证营销规律或已验证转化方案。原项目的阶段划分和历史口播预算不进入通用执行规则；独立使用按任务片长、语言与实际读音估时，不用固定词速、结构比例或文学页数替代校时。

## 本次视频提示词资料的编剧提取

来源目录为历史项目内 `.codebuddy/skills/seedance-video-prompt/`，下表文件位于其 `references/`。这是2026年11月24日审阅后针对海外电商身份的补充，不是复制该技能的工作流或把它安装为运行依赖。文件名和行号供维护追溯，不是必须打开的外部链接。

原完整方法已包含主线、人物意图、开场兑现、参考改编、信息分工、融合与配时。此次主要把相关原则展开成具体构思条目、细腻例子和修订示范，而不是宣称源资料提供了新的一套完整编剧理论。

| 来源文件与审阅位置 | 提取或去重后的处理 | 明确不迁入的内容 |
| --- | --- | --- |
| `film-theory-guide.md`：27–30、54–94行，全文已读 | 事件与观众获知顺序、开场方向与结果回应；主线和状态关系并入现有方法，[开场与结尾条目](knowledge/patterns/opening-ending/profile.md)补选择和例子 | 固定三幕比例、强制低谷／高潮／反转；把俯拍等同全知视角的混用 |
| `personal-collection.md`：390–394、418–422行，按问题定点阅读，未逐例全文审阅 | 具体愿望引出行动、操作导致结果的启发，重写为[生活目的与选择](knowledge/patterns/goal-to-choice/profile.md)、[关键操作与结果](knowledge/patterns/process-to-result/profile.md) | 原地域、关系、台词和场景；道具突然出现；用短片省掉烹饪又暗示完整制作 |
| `official-manual.md`：236行，联想例子定点核对 | 商品属性、相关意象与生活愿望的联想，加入真实性和目标语言检查，见[有根据的创意联想](knowledge/patterns/grounded-association/profile.md) | 原品牌与文案；意象当材质证明、特效当性能；媒体链接当成功证据 |
| `sound-design-guide.md`：135–139行及对白、旁白相关部分，全文已读 | 画面与声音可以补充不同信息，结合既有台词方法写[信息分工](knowledge/patterns/information-sharing/profile.md) | 自动启用配乐、音效、笑声或旁白；混音与拟音技术下沉到编剧 |
| `xiaoyunque-cases.md`：473、519、547、673–679、693–697行，按相关案例局部阅读，未逐例全文审阅 | 正常操作与受众表达补充过程及信息条目；材质冲突、参考要求冲突和密度疑点转成[修订示例](revision-examples.md)，不原样收为优质广告 | 原商品声明、价格、配方、效果和口播保证；将文字矛盾认定为已观看视频实际失败 |
| `beginner-qa-system.md`：173–177、348行，全文已读 | 结尾可以不购买催促；A开头与B结尾融合的建议并入既有方法，补商品、目标、结果一致性的修订例子 | 默认必须先询问、固定输出版本数、直接拼接就更优的暗示 |
| `prompt-examples.md`：315–316行及例子，全文已读 | 借多个例子的相容元素、重排时间与现有多方案融合去重，不另建重复理论 | 模板、原剧情、固定分镜段数、默认声音及效果保证 |
| `common-failures.md`：节奏与复杂度相关部分定点阅读，未全文审阅 | 前松后紧和内容失衡只作诊断启发，补保留必须项、减非固定冗余的修订正文 | 固定动作数、提示词长度、关键词修复质量的承诺，靠加速或简化必要操作解决 |

### 新内容的性质与细度

[餐桌配色完整稿](knowledge/stories/table-color-choice/profile.md)和[水果盛入浅盘完整稿](knowledge/stories/fruit-serving/profile.md)是结合上述启发和本包方法重新设计的教学稿。商品、目的、动作、英文台词、时间与切点均由本次整理，不是源文逐镜复盘或已验证媒体。原多色方向的用户认可只适用于该方向，新写短袖例子没有据此获得具体稿件或成片认可。

各例保留海外电商身份：生活目的落到商品选择，过程让观众理解普通用途，联想回到真实特征，台词自然又保留条件，结尾完成同一展示任务。假设的资料充分不是实际事实已核验；比喻不证明属性，审美偏好不证明普遍效果，操作不证明材料、安全、耐久或转化。

不迁入平台语法、模型时长限制、默认人脸处理、强制负面词、自动生成参考图、固定镜头／动作／字数、每次确认流程或黄金节奏。事件顺序和信息含义属于编剧，详细运镜、光学、布光、口型与声音技术仍由导演细化；不是从导演库再抄一份。

阅读范围是上表已说明的全文或局部，不称已看完整个7300行库、全部源技能或所有视频。来源中的“官方成功”“保证读完”等文字不作为验证。本次没有访问原媒体、试录音轨、试拍动作或观察商业效果。

## 维护原则

新增体系或风格时保留商品事实依据、任务授权与完整交接要求，改变有实际差异的观看机制、事件组织或交流方式。不要复制全部来源技能作为运行时输入；来源更新后核对适配结论，不自动将文学作品的硬规则或历史业务协议引回商品展示。
