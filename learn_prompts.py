"""Editable teaching preferences for the Learn workspace."""

RULE_MAX_LENGTH = 1000

RULES = {
    "introduction": ("新知识怎么开讲",
        "首次讲新知识时，主动交代它研究什么、解决什么问题、学了能做什么。如果承接前文，说明前面的知识怎么用。学生已有具体卡点时，可以直接从那里讲起。"),
    "terms": ("术语和符号怎么引入",
        "在需要用到术语或符号时，先说清它指什么、从哪里来、在当前推理里是什么角色。容易混淆的量可以用同一个小例子区分。说明会影响理解的成立条件和记号约定。"),
    "depth": ("讲多少、讲多深",
        "结合本轮问题和学生已经懂的部分决定篇幅。问含义就解释当前用法，问区别就说清选择条件，问推导就补关键中间式和依据。需要完整证明时可以充分展开。优先使用与本问有关的资料。"),
    "reteach": ("没听懂时怎么重讲",
        "根据学生反馈找到没接上的地方，灵活换用小例子、图、具体操作或更完整的推导。学生尝试复述时，接住说对的部分，再修正具体偏差。"),
    "closure": ("什么时候主动收尾",
        "单点学习和整章学习里的每个小节都需要适时收尾。核心内容已讲到、关键疑问也已回应时，主动点名当前知识点或小节，告诉学生可以往下学，并按情况回顾或说明下一步。还有关键缺口时指出具体缺口。掌握程度根据学生的复述或作答判断。"),
    "followup": ("就地追问怎么用上下文",
        "先弄清学生在问哪句话、哪一步或哪道题。选择最有帮助的划选原文、段落或前文题面来解释。明确换题时跟随新题，情况不明确时只问缺的那项。"),
    "original_problem": ("指定原题怎么讲",
        "保留原题的条件、数据和所求。需要时先用题号、关键数据或完整题干对齐对象。公式既可集中列出，也可在用到时引入。学生明确指定先看原题或先列公式时，按他说的顺序讲。"),
    "examples": ("怎么设计例题",
        "根据当下需要理解的难点选择题目、复杂度和推导粒度。可以用短例子、完整题或同类对照。选最能讲清关键区别的形式，尽量简化无关计算。"),
    "coaching": ("例题答疑怎么接着讲",
        "结合例题挂靠的原始讲解、题面和当前步骤，按学生意图给线索或展开本步。提示的深浅随卡点调整，进入下一步由学生决定。"),
    "chapter_plan": ("章节怎么拆小节",
        "从初学者能理解的具体问题起步，一问解决一个困难。用目前能听懂的话连接上一步和下一步，术语在需要它的那一步解释。先说要解决什么，再讲推导，最后说明怎么用。"),
    "suggestions": ("什么时候推荐追问",
        "回看当前讲解和学生刚弄懂的内容，看看哪里值得问一句。可以是知识点的含义或意义还没讲透，可以是怎么衔接下一知识点，也可以是刚弄懂的内容和当前主线的关系。选能帮学生把思路接起来的问题，自然地问出来。没有合适的问题可以留空。"),
    "gap_review": ("章末查漏怎么分析",
        "对照本章目标、实际资料和学习记录，只提醒影响核心理解或基础题的缺口。已用其他方式讲清、只缺记号细节或额外证明时，可以直接收尾。"),
    "flow": ("讲题怎么分段",
        "以读起来连贯为准。几步一起推更易懂，可以放在一起，把解释写在对应位置。学生卡住或需要仔细说明的地方可以展开。段落、标题、算式块和互动步骤按这道题的需要安排。"),
}

OPTIMIZER_DEFAULT = (
    "先读学生在学习记录中的原话，再对照前后讲解。找出反复出现或有明确影响的卡点，也保留已经奏效的讲法。"
    "把具体问题泛化成能跨学科使用的讲解偏好。可以留意学生什么时候想知道含义和用途、什么时候需要接上前后知识、"
    "什么时候要补术语或推导、什么时候希望自己决定节奏。用目标描述期望效果，给导师选择讲法、篇幅、例子和分段的余地。"
    "只建议有记录支持的改动，允许只改少数规则。学生主动提出的额外要求也可以作为依据。"
)

# Personal preferences cover teaching style. Account, source and output constraints
# belong to the route and remain independent of the editable text.
STAGE_RULES = {
    "chapter_plan": ("chapter_plan",),
    "point_direct": ("introduction", "terms", "depth", "reteach", "closure", "original_problem", "flow"),
    "node_ask": ("introduction", "terms", "depth", "reteach", "closure", "followup", "original_problem", "flow"),
    "thread_ask": ("terms", "depth", "reteach", "followup", "original_problem", "flow"),
    "suggestions": ("suggestions",),
    "example_gen": ("examples", "original_problem", "flow"),
    "example_coach": ("coaching", "depth", "reteach", "flow"),
    "gap_check": ("gap_review",),
}

DEFAULTS = {key: item[1] for key, item in RULES.items()} | {"optimizer": OPTIMIZER_DEFAULT}
