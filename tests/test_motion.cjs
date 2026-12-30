// 虚拟时钟下检查平滑跟随，不需要浏览器、麦克风和云端。
const {test} = require('node:test');
const assert = require('node:assert/strict');
let now = 0;
global.window = {};
global.performance = {now: () => now};
require("node:vm").runInThisContext(require("node:fs").readFileSync(__dirname + "/../web/prompt.js", "utf8"));

function read(cps) {
  now = 10;
  const p = new window.Prompter({}, {});
  p.clauses = [{normStart:0, normEnd:400}];
  p.setCurrent = i => {p.curIdx = i};
  p.scrollTo = () => {};
  p.onLevel(-85);
  p.onLevel(-12); p.onLevel(-12);
  const tick = ms => {
    for (let i=0; i<ms; i+=10) {now+=10; p.render(false);}
  };
  for (let i=1; i<=6; i++) {
    p.onCursor({p: Math.round(i * cps / 2), frozen:false, conf:1});
    tick(500);
  }
  return {p,tick};
}
test('快读多预留，慢读少预留', () => {
  for (const [rate,min,max] of [[10,4.5,6.5],[8,3.5,5.5],[3,1,2.4]]) {
    const {p} = read(rate);
    const lead = p.disp-p.p;
    assert.ok(lead>=min && lead<=max, rate+' cps, lead='+lead);
  }
});
test('无结果时限制盲滚，停顿后不继续走', () => {
  const {p,tick}=read(8);
  tick(3000);
  assert.ok(p.disp-p.p<=5.5);
  for (let i=0;i<3;i++) p.onLevel(-90);
  tick(20);
  const stopped=p.disp;
  tick(1200);
  assert.ok(p.frozen); assert.equal(p.disp,stopped);
});
test('回读即落到实际位置，跳读不拉高语速', () => {
  const {p,tick}=read(8);
  p.onCursor({p:5,rewound:true,frozen:false});
  assert.equal(p.disp,5);
  tick(100);
  p.onCursor({p:155,reacquired:true,frozen:false});
  tick(100);
  assert.ok(p.disp>=155 && p.disp<157);
});
test('停顿时迟到的句尾不能在开口瞬间闪去下一句', () => {
  const {p,tick}=read(8);
  for (let i=0;i<3;i++) p.onLevel(-90);
  const stopped=p.disp;
  p.onCursor({p:32,frozen:true,final:true,advanced:8});
  tick(1200);
  p.onLevel(-10); p.onLevel(-10);
  p.onCursor({p:32,frozen:false,advanced:0});
  tick(250);
  assert.equal(p.disp,stopped);
  p.onCursor({p:12,rewound:true,frozen:false});
  assert.equal(p.disp,12);
});
test('预读刚到断句处时仍标黄最后一个字所属句子', () => {
  const {p,tick}=read(8);
  p.clauses=[{normStart:0,normEnd:29},{normStart:29,normEnd:400}];
  p.onCursor({p:29, frozen:false, advanced:5});
  p.resetSpeed();
  tick(20);
  assert.equal(p.curIdx,0);
  p.onCursor({p:30,frozen:false,advanced:1});
  tick(20);
  assert.equal(p.curIdx,1);
});

test('弱声连续快读（故障A重放）：持续可信新结果恢复显示且不盲滚', () => {
  now = 1000;
  const p = new window.Prompter({}, {});
  p.clauses = [{normStart: 0, normEnd: 1053}];
  p.setCurrent = i => { p.curIdx = i; };
  p.scrollTo = () => {};
  p.frozenLocal = false;
  p.frozenRemote = false;
  p.p = 188;
  p.disp = 181;
  p.curIdx = 0;
  const samples = [
    [0,186,66520,1,180], [809,189,67240,1,260],
    [1483,196,67960,0.857,140], [2195,201,68680,1,220],
    [3115,206,69400,1,400], [5233,219,71560,1,340],
    [5797,224,72280,1,220],
  ];
  for (const [dt, pos, end, score, lag] of samples) {
    now = 1000 + dt;
    p.onCursor({
      p: pos, frozen: true, conf: score, final: false,
      audioEndMs: end, lagMs: lag, rewound: pos === 186,
      reacquired: pos === 219, advanced: Math.max(0, pos - p.p),
    });
    p.render(false);
  }
  assert.equal(p.p, 224);
  assert.equal(p.disp, 224);
  assert.equal(p.lead, 0);
  assert.equal(p.awaitSpeech, false);
  // 停止说话后不再继续往前走
  now += 1500;
  p.render(false);
  assert.equal(p.disp, 224);
});

test('弱声电平（-80dB底噪 / -56dB说话）自适应门限能正常开口与停顿', () => {
  now = 100;
  const p = new window.Prompter({}, {});
  for (let i = 0; i < 10; i++) p.onLevel(-80);
  assert.equal(p.speaking, false);
  assert.equal(p.frozenLocal, true);
  p.onLevel(-56); p.onLevel(-56);
  assert.equal(p.speaking, true);
  assert.equal(p.frozenLocal, false);
  p.onLevel(-80); p.onLevel(-80); p.onLevel(-80);
  assert.equal(p.speaking, false);
  assert.equal(p.frozenLocal, true);
});

test('冻结中收到的有效回读保留方向，恢复后能把 disp 调小且不拉高语速', () => {
  const {p, tick} = read(8);
  p.clauses = [{normStart: 0, normEnd: 180}, {normStart: 180, normEnd: 210}, {normStart: 210, normEnd: 400}];
  p.onCursor({p: 225, reacquired: true, frozen: false, conf: 1, audioEndMs: 80000});
  assert.equal(p.disp, 225);
  assert.equal(p.curIdx, 2);
  // 两端同时冻结
  for (let i = 0; i < 3; i++) p.onLevel(-85);
  now += 500;
  p.onCursor({p: 196, rewound: true, frozen: true, conf: 1, final: false, audioEndMs: 84280, lagMs: 120});
  p.render(false);
  // 单条消息先不急着动
  assert.equal(p.disp, 225);
  // 恢复电平后，哪怕只是解冻通知或推进 1 字，也能把 disp 调小到回读位置
  p.onLevel(-12); p.onLevel(-12);
  now += 300;
  p.onCursor({p: 197, frozen: false, conf: 1, final: false, audioEndMs: 84920, lagMs: 180, advanced: 1});
  p.render(false);
  assert.equal(p.disp, 197);
  assert.equal(p.curIdx, 1);
  assert.equal(p.velocity, 0);
  // 再测连续跳读与回读（315 -> 282 -> 306）在远端冻结下连续恢复
  now += 400;
  p.onCursor({p: 315, reacquired: true, frozen: false, conf: 1, final: false, audioEndMs: 90000, lagMs: 150});
  assert.equal(p.disp, 315);
  now += 400;
  p.onCursor({p: 282, rewound: true, frozen: true, conf: 1, final: false, audioEndMs: 91000, lagMs: 150});
  now += 500;
  p.onCursor({p: 306, reacquired: true, frozen: true, conf: 1, final: false, audioEndMs: 91700, lagMs: 150});
  p.render(false);
  assert.equal(p.disp, 306);
  assert.equal(p.velocity, 0);
});

test('低置信、旧时间戳、滞后过大或旧句尾不能单独解冻；兼容无时间戳旧消息', () => {
  const {p} = read(8);
  for (let i = 0; i < 3; i++) p.onLevel(-85);
  const stopped = p.disp;
  // 低置信/waiting/高lag/final均不解冻
  now += 300;
  p.onCursor({p: stopped + 4, frozen: true, conf: 0.4, final: false, audioEndMs: 5000, lagMs: 200});
  now += 300;
  p.onCursor({p: stopped + 8, frozen: true, conf: 1, low: true, final: false, audioEndMs: 5500, lagMs: 200});
  now += 300;
  p.onCursor({p: stopped + 12, frozen: true, conf: 1, final: false, audioEndMs: 6000, lagMs: 1500});
  now += 300;
  p.onCursor({p: stopped + 14, frozen: true, conf: 1, final: true, audioEndMs: 6200, lagMs: 200});
  p.render(false);
  assert.equal(p.disp, stopped);
  // 兼容无 audioEndMs/lagMs 的旧格式消息：连续两条可信非最终推进可恢复
  now += 400;
  p.onCursor({p: stopped + 16, frozen: true, conf: 1, final: false});
  now += 400;
  p.onCursor({p: stopped + 20, frozen: true, conf: 1, final: false});
  p.render(false);
  assert.equal(p.disp, stopped + 20);
});

// ---- 阅读位置（居中/顶部）与手动拖动查看 ----
function mockPrompter({mode = "center", h = 390, lh = 52} = {}) {
  now = 1000;
  global.getComputedStyle = () => ({paddingTop: "14px"});
  const lines = {
    style: {},
    parentElement: {clientHeight: h},
  };
  const p = new window.Prompter({anchorMode: mode}, {lines});
  p.clauses = [
    {normStart: 0, normEnd: 10, text: "第一句话在这里"},
    {normStart: 10, normEnd: 20, text: "第二句话在这里"},
    {normStart: 20, normEnd: 30, text: "第三句话在这里"},
  ];
  p.clEls = p.clauses.map((_, i) => ({
    offsetTop: 14 + i * lh,
    offsetHeight: lh,
    classList: {add() {}, remove() {}, toggle() {}},
    dataset: {i: String(i)},
  }));
  p.lineHeight = lh;
  p.viewHeight = h;
  p.curIdx = 0;
  p.scrollY = null;
  p.layout = null;
  p.setCurrent = (i) => { p.curIdx = i; };
  p.render = () => {};
  return p;
}

test('阅读位置可切换：原来居中阅读的锚点不变，顶部模式把首行贴到顶部', () => {
  const p = mockPrompter({mode: "center"});
  p.disp = 0;
  p.scrollTo(0, false);
  const center = p.scrollY;
  assert.ok(center < 0, "居中模式首行会向下让出上方空间: " + center);
  assert.ok(Math.abs(14 - center - 390 * 0.37) < 0.01);
  p.setAnchorMode("top");
  assert.equal(p.scrollY, 0, "顶部模式首行贴着屏幕上方");
  p.scrollTo(1, false);
  // 换到下一句时当前行仍钉在顶部；不是把整个文案块垂直居中
  p.disp = 10;
  p.scrollTo(1, false);
  assert.equal(p.scrollY, 52);
  p.setAnchorMode("center");
  assert.ok(p.scrollY < 0, "切回居中模式恢复原来的阅读锚点");
});

test('上下拖动查看文案，松手后落到手指停下的那一行并恢复自动跟随', () => {
  const p = mockPrompter({mode: "top"});
  p.beginManual();
  assert.equal(p.manualHold, true);
  p.manualScrollTo(52);
  assert.equal(p.scrollY, 52);
  assert.equal(p.positionAtAnchor(), 10, "应落在第二句开头");
  p.manualScrollTo(9999);
  assert.equal(p.positionAtAnchor(), 20, "拖到底停到最后一句");
  p.manualScrollTo(-999);
  assert.equal(p.positionAtAnchor(), 0, "拖到顶停在第一句");
  // 居中模式同样可用；拖动时暂停自动滚动，seekTo 后恢复
  p.setAnchorMode("center");
  p.manualScrollBy(60);
  assert.ok(p.scrollY !== null);
  p.seekTo(10);
  assert.equal(p.p, 10);
  assert.equal(p.disp, 11, "停在句首时也把新选中的句子标为当前句");
  assert.equal(p.manualHold, false);
  assert.equal(p.awaitSpeech, false);
  assert.ok(p._seekPendingUntil > now, "等待后端 manual 游标确认");
});

test('手动 seek 期间忽略在途的旧位置游标', () => {
  const p = mockPrompter({mode: "center"});
  p.p = 10;
  p.disp = 10;
  p.frozenLocal = false;
  p.frozenRemote = false;
  p.awaitSpeech = false;
  p._seekPendingUntil = now + 1500;
  p.onCursor({p: 25, frozen: false, conf: 1});
  assert.equal(p.p, 10, "旧游标不能把刚拖到的新位置拉回去");
  p._seekPendingUntil = 0;
  p.onCursor({p: 25, frozen: false, conf: 1});
  assert.equal(p.p, 25);
});
