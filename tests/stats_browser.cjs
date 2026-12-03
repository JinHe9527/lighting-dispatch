const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { chromium } = require("playwright");

const url = process.env.DISPATCH_TEST_URL;
const sessions = JSON.parse(process.env.STATS_TEST_SESSIONS);
const labels = ["下单量", "已接单量", "已完成量", "预计工时（分钟）", "实际工时（分钟）", "完成单平均用时（分钟）", "有单天数", "参与人数"];
const expected = {
  admin: [6,5,2,150,48,19,2,3], readonly: [6,5,2,150,48,19,2,3],
  lead: [4,3,1,90,40,30,2,2], team: [5,4,1,120,40,30,2,2],
  staff: [3,3,1,90,25,15,2,1], intern: [0,0,0,0,0,"—",0,0],
};

async function exportRows(page) {
  const download = page.waitForEvent("download");
  await page.locator("#statsCsv").click();
  const path = await (await download).path();
  const csv = (await fs.readFile(path, "utf8")).replace(/^\uFEFF/, "");
  return csv.split("\r\n").map(row => Array.from(row.matchAll(/"((?:[^"]|"")*)"/g), m => m[1].replace(/""/g, '"')));
}

async function verify(page, role, values, detail) {
  const valuesText = values.map(String);
  await page.waitForFunction(want => [...document.querySelectorAll(".metric strong")].map(el => el.textContent).join("|") === want, valuesText.join("|"));
  assert.deepEqual(await page.locator(".metric span").allTextContents(), labels);
  const summary = await page.evaluate(() => statsData);
  const keys = ["orders","accepted","completed"];
  for (const slice of [summary.byDay, summary.byType]) {
    assert.deepEqual(keys.map(key => slice.reduce((sum, item) => sum + item[key], 0)), values.slice(0,3));
  }
  for (const day of summary.byDay) {
    const title = await page.locator(".trend-col").filter({visible:true}).evaluateAll(nodes => nodes.map(n => n.title));
    assert.ok(title.includes(day.date+"：下单 "+day.orders+"，已接 "+day.accepted+"，完成 "+day.completed));
  }
  for (const type of summary.byType) {
    const row = page.locator(".type-row").filter({has: page.getByText(type.task_type,{exact:true})});
    assert.ok((await row.innerText()).includes("下单 "+type.orders+" · 已接 "+type.accepted+" · 完成 "+type.completed));
  }
  if (detail) {
    await page.locator('[data-person="test:staff"]').click();
    await page.locator(".detail-order").first().waitFor();
    const [orders, segments, minutes] = detail;
    assert.equal(await page.locator(".detail-order").count(), orders);
    const texts = await page.locator(".detail-order").allTextContents();
    assert.equal(texts.reduce((n,t) => n+Number(t.match(/本人 ([\d.]+) 分钟/)[1]),0), minutes);
    assert.equal(await page.locator(".detail-order span.dim").count(), segments);
  }
  const rows = await exportRows(page);
  for (const [i,label] of labels.entries()) assert.equal(rows.find(r=>r[0]===label)[1], valuesText[i]);
  for (const day of summary.byDay) assert.deepEqual(rows.find(r=>r[0]===day.date).slice(1), keys.map(k=>String(day[k])));
  for (const type of summary.byType) assert.deepEqual(rows.find(r=>r[0]===type.task_type).slice(1,4), keys.map(k=>String(type[k])));
  if (detail) {
    const lines = rows.slice(rows.findIndex(r=>r[0]==="个人明细")+1);
    assert.equal(new Set(lines.map(r=>r[1])).size, detail[0]);
    assert.equal(lines.filter(r=>Number(r[3])>0).length,detail[1]);
    assert.equal(lines.reduce((n,r)=>n+Number(r[6]),0),detail[2]);
    assert.equal(lines.reduce((n,r)=>n+Number(r[7]),0),1);
    const staff = summary.byPerson.find(p=>p.open_id==="test:staff");
    assert.deepEqual(rows.find(r=>r[0]===staff.name).slice(1,4),[String(detail[0]),"1",String(detail[2])]);
  } else {
    assert.equal(await page.locator("[data-person]").count(),0);
    assert.ok(!rows.some(r=>r.includes("测试师傅")));
  }
  console.log(role, values.slice(0,3).join("/"), "页面、明细权限、CSV 一致");
}

async function main() {
  const browser = await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH || undefined});
  try {
    for (const [role,values] of Object.entries(expected)) {
      const context = await browser.newContext({viewport:{width:role==="admin"?1280:390,height:850}});
      await context.addCookies([{name:"sid",value:sessions[role],url}]);
      const page = await context.newPage();
      page.setDefaultTimeout(10000);
      const errors = [];
      page.on("pageerror",error => errors.push(error.message));
      await page.goto(url+"/?page=stats");
      const detail = role==="team"||role==="intern"?null:role==="lead"?[2,3,25]:[3,3,25];
      await verify(page,role,values,detail);
      if (role==="admin") {
        let release;
        const wait = new Promise(resolve => { release=resolve; });
        const held = page.waitForRequest(req=>new URL(req.url()).searchParams.get("group")==="设备组" && req.url().includes("/api/stats"));
        await page.route("**/api/stats?**", async route => {
          const p = new URL(route.request().url()).searchParams;
          if (p.get("group")==="设备组") await wait;
          await route.continue();
        });
        await page.locator('[data-statsgrp="设备组"]:visible').first().click();
        await held;
        assert.ok(await page.locator("#statsCsv").isDisabled());
        await page.locator('[data-statsgrp="灯光组"]:visible').first().click();
        await verify(page,"管理员筛选灯光组",expected.lead,[2,3,25]);
        const late=page.waitForResponse(r=>r.url().includes("/api/stats")&&new URL(r.url()).searchParams.get("group")==="设备组");
        release();
        await late;
        await page.unroute("**/api/stats?**");
        let resume;
        const pending=new Promise(resolve=>{resume=resolve});
        await page.route("**/api/stats?**", async route=>{
          if(new URL(route.request().url()).searchParams.get("person")==="test:lead")await pending;
          await route.continue();
        });
        const slowDetail=page.waitForRequest(r=>new URL(r.url()).searchParams.get("person")==="test:lead");
        await page.locator('[data-person="test:lead"]').click();
        await slowDetail;
        assert.ok(await page.locator("#statsCsv").isDisabled());
        await page.locator('[data-person="test:staff"]').click();
        await page.locator(".detail-order").first().waitFor();
        const lateDetail=page.waitForResponse(r=>new URL(r.url()).searchParams.get("person")==="test:lead");
        resume();
        await lateDetail;
        assert.deepEqual(await page.evaluate(()=>[statsPerson,statsPersonData.person]),["test:staff","test:staff"]);
        const refreshed=page.waitForResponse(r=>r.url().includes("/api/stats")&&new URL(r.url()).searchParams.get("group")==="灯光组");
        await page.locator("#refresh").click();
        await refreshed;
        await page.waitForFunction(()=>document.querySelector(".metric strong")?.textContent==="4");
      }
      if(role==="staff") {
        await page.goto(url+"/?page=work");
        await page.locator('[data-start="5"]').waitFor();
        const states=await page.evaluate(()=>{
          const order=state.orders.find(o=>o.id===5);
          const buttonFor=extra=>{
            const el=document.createElement("div");
            el.innerHTML=workStartButton({...order,...extra});
            return el.firstElementChild;
          };
          const future=new Date(Date.now()+3*3600000);
          const early=buttonFor({scheduled_start:future.toISOString(),scheduled_end:new Date(+future+60000).toISOString()});
          const transfer=buttonFor({transfer:{status:"open"}});
          state.orders.push({id:-1,assignee_id:me.open_id,status:"in_progress"});
          const busy=buttonFor({});
          state.orders.pop();
          early.dataset.startAt=Date.now()-1;
          document.body.append(early);
          const wasEarly=early.disabled;
          updateTimers();
          early.remove();
          return [wasEarly,early.disabled,transfer.disabled,busy.disabled];
        });
        assert.deepEqual(states,[true,false,true,true]);
      }
      if(role==="intern") {
        const links=await page.evaluate(()=>navFor(navKey()).map(i=>i.id));
        assert.ok(!links.includes("request")&&!links.includes("open"));
      }
      assert.deepEqual(errors,[]);
      await context.close();
    }
  } finally { await browser.close(); }
}
main().catch(error=>{console.error(error);process.exitCode=1});
