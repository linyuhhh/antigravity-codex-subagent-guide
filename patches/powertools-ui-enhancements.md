# `agy-powertools` 面板 UI 增强补丁说明

针对 `agy-powertools` 插件前端文件 `~/.gemini/config/plugins/agy-powertools/lib/native-panels.js`（测试版本 `2.20.26`），提供两项轻量无侵入增强：

1. **精准统计真实助手回复轮数**并在底部状态栏（`tok/s` 旁）实时显示 `用户X · 助手Y轮`（满足 `≥2 轮 && 助手 ≥15 轮` 时自动变绿）。
2. **修复停靠侧栏模式（面板宽度 `≤720px`）无法展开子代理切换侧边栏**的问题，改为右侧紧凑贴边抽屉（宽 `min(230px, 78%)`）。

> 修改前请先备份原文件，修改后执行 `node --check native-panels.js` 确认语法无误，并重启/重载 Antigravity 生效。

---

## 补丁一：精确计算真实助手回复轮数

### 原因
Powertools 原生使用 `turns.reduce((acc, tr) => acc + tr.steps.length, 0)` 统计步数，但 Codex 在调用工具前输出的中间说明文本也会被拆成独立 `step`，导致显示数字通常比中转站实际“助手回复轮数”虚高 30%–45%。

### 改动点

1. 在 `totalSteps` 计算后新增 `assistantRounds`：

```js
const totalSteps=turns.reduce((acc,tr)=>acc+(Array.isArray(tr?.steps)?tr.steps.length:0),0)||Number(session?.step)||0;
const assistantRounds=turns.length>0
  ?turns.reduce((acc,tr)=>{
      const st=Array.isArray(tr?.steps)?tr.steps:[];
      if(!st.length)return acc;
      let r=0;
      for(const s of st){if(Array.isArray(s?.toolCalls)&&s.toolCalls.length>0)r++;}
      const last=st[st.length-1];
      if(!(Array.isArray(last?.toolCalls)&&last.toolCalls.length>0)&&(String(last?.text||'').trim()||String(tr?.text||'').trim()))r++;
      return acc+r;
    },0)
  :(Number(session?.step)||0);
```

2. 在 `speedTriggerEl` 后新增底部栏轮数胶囊 `turnStepEl`：

```js
const showTurnStepEl=Boolean(session&&(turnCount>0||assistantRounds>0));
const turnStepQualified=turnCount>=2&&assistantRounds>=15;
const turnStepEl=showTurnStepEl?h('span',{
  className:'pt-subws-metric-btn',
  'data-testid':'agy-ext-subagent-turns-steps',
  'aria-label':text(`用户 ${turnCount} 轮 · 助手 ${assistantRounds} 轮`,`User ${turnCount} · Assistant ${assistantRounds}`),
  'data-pt-tip':text(`用户轮次: ${turnCount} · 助手回复轮数: ${assistantRounds}（原始步数: ${totalSteps}）`,`User turns: ${turnCount} · Assistant turns: ${assistantRounds} (raw steps: ${totalSteps})`),
  'data-pt-tip-place':'top',
  style:{
    color:turnStepQualified?'var(--success, #22c55e)':'var(--muted-foreground)',
    cursor:'default',
    pointerEvents:'auto'
  }
},
  h('span',{translate:'no'},text(`用户${turnCount} · 助手${assistantRounds}轮`,`U${turnCount} · A${assistantRounds}`))):null;
```

3. 在 `.pt-subws-composer-meta` 中将 `turnStepEl` 放在 `speedTriggerEl` 之后渲染。

---

## 补丁二：停靠窄面板支持展开右侧紧凑小侧边栏

### 原因
原 CSS 在 `@container agy-subws (max-width:720px)` 与 `@media(max-width:760px)` 下将 `.pt-subws-side` 硬设为 `display:none`，导致停靠模式点击右上角切换侧栏按钮无任何反应。

### 改动点

1. 给 `.pt-subws-body` 增加 `position:relative`；
2. 将两处 `display:none` 改为右侧紧凑悬浮抽屉：

```css
@container agy-subws (max-width:720px){
  .pt-subws-side{position:absolute;top:0;right:0;bottom:0;width:min(230px,78%);max-width:240px;z-index:25;box-shadow:-8px 0 24px rgba(0,0,0,.28)}
}
@media(max-width:760px){
  .pt-subws-side{position:absolute;top:0;right:0;bottom:0;width:min(230px,78%);max-width:240px;z-index:25;box-shadow:-8px 0 24px rgba(0,0,0,.28)}
  .pt-subws-scroll{padding:12px 16px}
  .pt-subws-composer-wrap,.pt-subws-composer-inner{padding:0 16px}
}
```

3. 将侧栏默认状态改为停靠时默认收起、完整视图默认展开：

```js
const [sidebarOpen,setSidebarOpen]=R.useState(()=>!isDocked);
```
