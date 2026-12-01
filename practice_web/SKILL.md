---
name: work-practice
description: 为 Work 练习簿创建和管理题组。根据课程笔记、错题或用户材料生成单选、多选、判断、填空和简答题，批量导入、更新题组资料、归档或读取练习统计。
---

# Work 练习簿

练习簿页面位于 `/practice/`，Agent API 位于同一站点的 `/practice/api/agent`。使用当前用户的 Agent 令牌管理该用户的题库。

## 连接与请求

将 `WORK_PRACTICE_ORIGIN` 设为你部署的站点地址。本地开发时可使用 `http://127.0.0.1:8000`。

```powershell
curl.exe --fail-with-body -H "Authorization: Bearer $env:WORK_PRACTICE_TOKEN" "$env:WORK_PRACTICE_ORIGIN/practice/api/agent/groups"
```

请求体使用下表所示的 JSON。写操作遇到超时，先读取题组确认服务端是否已应用，避免重复提交。

1. 从安全的运行环境读取 `WORK_PRACTICE_TOKEN`。若缺失，请用户在站内「Agent 管理」查看或创建令牌，再通过客户端的密钥设置注入环境变量。避免把令牌写进题目文件、对话、脚本或日志。
2. 所有接口均发送 `Authorization: Bearer <token>`。有请求体时使用 `Content-Type: application/json`。HTTP 401 表示令牌缺失、无效或已撤销。禁止在收到重定向时转发令牌。浏览器登录 Cookie 和答疑 API Key 分别用于其他操作。
3. 先列出题组识别目标。使用返回的稳定 ID 更新已有题组。新建时为题组及题目分配稳定的来源键，键只用字母、数字和 `._:-`，以字母或数字开头，最长 80 字符。

| 操作 | 路径（相对 API） | JSON |
| --- | --- | --- |
| 列出个人题组（含归档） | GET `/groups` | 无 |
| 查看一个题组里的题干 | GET `/groups/{groupId}/questions` | 无 |
| 创建题组 | POST `/groups` | `{"key":"sets-week-1","title":"集合基础","subject":"数学","description":"集合与子集"}`。创建子题组时加 `"parentId":"父题组 ID"` |
| 更新题组资料或归档、恢复 | PATCH `/groups/{groupId}` | 仅填需更新的 `title`、`description`、`subject`、`archived` |
| 批量加题 | POST `/groups/{groupId}/questions` | `{"questions":[...]}`，可同时提供 `lessons` |
| 读取累计统计 | GET `/stats` | 无 |

## 批量出题

- 先核对材料和答案。缺少足够依据时，询问缺失资料或舍弃不确定的题。
- 按用户指定的题数、难度、章节和题型组织。用户明确要求导入时可以直接写入。用户要求先审阅时，先给预览并等待确认。
- 每题提供 `key`、`type`、`prompt`、`answer`，尽量附上解释思路的 `explanation`。难度 `level` 可填「基础」「进阶」「挑战」。题干、选项、解析使用纯文本，可换行。
- 单选和多选的选项下标从 **0** 开始。多选按集合判分。
- 填空按空的顺序逐一比对，每空可以提供多个等价答案。忽略大小写、首尾及重复空白，统一全角半角。
- 简答提交后展示参考答案，供学习者自评。

```json
{
  "questions": [
    {"key":"q-single","type":"single","prompt":"空集有几个元素？","options":["0 个","1 个","无限多个"],"answer":[0],"explanation":"空集不包含任何元素。"},
    {"key":"q-multiple","type":"multiple","prompt":"哪个是集合 {1, 2} 的子集？","options":["{}","{3}","{1}"],"answer":[0,2],"explanation":"空集是每个集合的子集，且 1 属于原集合。"},
    {"key":"q-boolean","type":"boolean","prompt":"空集是任何集合的子集。","answer":true,"explanation":"空集中没有违反子集条件的元素。"},
    {"key":"q-fill","type":"fill","prompt":"一个 3 元集合共有 {{1}} 个子集，其中真子集有 {{2}} 个。","answer":[["8","八"],["7","七"]],"explanation":"每个元素有选或不选两种状态，从 8 个子集中排除原集合。"},
    {"key":"q-short","type":"short","prompt":"解释集合与子集的关系。","answer":"A 是 B 的子集，表示 A 的每个元素也属于 B。","explanation":"可以用包含关系或元素条件表述。"}
  ]
}
```

每批 1–50 题。相同题组键及相同资料可以重复创建；同一题组内相同键及相同内容可以重试导入。若键相同且资料不同，接口返回 409。收到 409 先核对冲突，保留已作答的原题。整批校验通过才会写入。

### 带知识页的习题

给题目增加 `lessonId`，值为知识页的 `key`。现有出题字段照常填写。每批可提交最多 60 个 `lessons` 对象，也可引用同一题组已导入的知识页。共享前置知识单独创建一页，只需在相关题目页填它的 `key`。

```json
{
  "questions": [
    {"key":"edge-count-1","type":"fill","prompt":"一棵 7 个结点的非空树有 {{1}} 条边。","answer":[["6"]],"explanation":"除根之外每个结点都有一条来自双亲的边。","lessonId":"edge-count-lesson"}
  ],
  "lessons": [
    {
      "key":"edge-count-lesson",
      "title":"从双亲关系数边",
      "overview":"非空树中根没有双亲，其余每个结点有一位双亲。",
      "steps":["找出根结点。","把其余结点分别与来自双亲的边配对。"],
      "example":"根 P 有孩子 Q 和 R。两条边分别连到 Q 和 R。",
      "pitfall":"路径长按经过的边计数。",
      "sources":["课程课件第 5 页"],
      "prerequisites":[],
      "diagram":[["P",50,5,-1],["Q",25,65,0],["R",75,65,0]],
      "table":[["结点","来自双亲的边"],["P","没有"],["Q","1 条"],["R","1 条"]]
    }
  ]
}
```

知识页使用纯文本字段，站点负责渲染 HTML。可选 `diagram` 每个结点为 `[名称, x, y, 双亲索引]`，横纵坐标为 0–100 的整数，根的双亲索引为 −1，其余索引从 0 开始且指向此前的结点。可选 `table` 第一行为表头，后续各行列数一致。题目引用、前置链接和知识页循环依赖会在同一批次检查。

成功后报告题组名、新增题数和跳过的重复题数。题组链接由站点地址和 `/practice/?group={groupId}` 组成。
