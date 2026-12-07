// 640×480 のホスト試作を、実際の隔離エンジンにつないで検証する。
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const readline = require('node:readline');
const path = require('node:path');
const fs = require('node:fs/promises');
const os = require('node:os');

async function main() {
  const [rclone, screenshots] = process.argv.slice(2);
  assert(rclone && screenshots, 'rclone と画像の出力ディレクトリが必要です');
  const fixture = await fs.mkdtemp(path.join(os.tmpdir(),'cs-ui-'));
  const flag = path.join(fixture,'block');
  const started = path.join(fixture,'started');
  const wrapper = path.join(fixture,'rclone-fixture');
  await fs.writeFile(wrapper, [
    '#!/usr/bin/env python3','from pathlib import Path','import os, sys, time',
    `if Path(${JSON.stringify(flag)}).exists():`,
    `    Path(${JSON.stringify(started)}).write_text("ready")`,
    '    time.sleep(60)',
    `os.execv(${JSON.stringify(path.resolve(rclone))}, [${JSON.stringify(path.resolve(rclone))}, *sys.argv[1:]])`,
    ''
  ].join('\n'),{mode:0o700});
  let child, browser;
  const stopHost = async () => {
    if (!child || child.exitCode!==null || child.signalCode!==null) return;
    const ended=new Promise(resolve=>child.once('exit',resolve));
    child.kill('SIGINT');
    assert.equal(await ended,0);
  };
  const host = (binary, resume) => {
    child=spawn(process.env.PYTHON || 'python',[
      path.join(__dirname,'run-cloud-app.py'),'--rclone',binary,'--port','0',
      ...(resume?['--resume',resume]:[])
    ],{stdio:['ignore','pipe','pipe']});
    return new Promise((resolve,reject)=>{
      let port, root;
      const finish=()=>{if(port&&root){clearTimeout(timer);resolve({port,root});}};
      const timer=setTimeout(()=>reject(Error('サーバーの起動待ち')),10000);
      readline.createInterface({input:child.stdout}).on('line',line=>{
        const match=line.match(/Cloud Sync host: (\d+)/);
        if(match){port=Number(match[1]);finish();}
      });
      readline.createInterface({input:child.stderr}).on('line',line=>{
        const match=line.match(/^Cloud Sync 保全先: (.+)$/);
        if(match){root=match[1];finish();}
      });
      child.once('exit',code=>{clearTimeout(timer);reject(Error('サーバー終了 '+code));});
    });
  };
  try {
    const {port,root} = await host(wrapper);
    browser = await chromium.launch({
      executablePath:process.env.CHROMIUM || '/usr/bin/chromium',
      args:['--no-sandbox','--disable-dev-shm-usage']
    });
    const page = await browser.newPage({viewport:{width:640,height:480},locale:'ja-JP'});
    const errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    await page.addInitScript(()=>{
      window.testPad=Array.from({length:16},()=>({pressed:false}));
      Object.defineProperty(navigator,'getGamepads',{value:()=>[{buttons:window.testPad}]});
    });
    await page.goto(`http://127.0.0.1:${port}/`);
    const heading = (name) => page.getByRole('heading',{name,exact:true});
    const key = value => page.keyboard.press(value);
    const focus = text => page.getByRole('button',{name:text}).first().focus();
    const choose = async text => { await focus(text); await key('a'); };
    const waitText = text => page.getByText(text,{exact:true}).waitFor();
    const screenshot = file => page.screenshot({path:path.join(screenshots,file)});
    async function pad(index) {
      await page.evaluate(async index=>{
        window.testPad[index].pressed=true;
        await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
        window.testPad[index].pressed=false;
        await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      },index);
    }
    await waitText('初回未同期');
    await waitText('オフライン');
    await screenshot('cloud-sync-r4-home.png');
    await focus(/今すぐ同期/);
    await pad(13);
    assert.match(await page.locator('button:focus').innerText(),/同期対象/);
    await pad(0);
    await heading('同期対象').waitFor();
    await choose(/セーブデータ/);
    await page.getByRole('button',{name:/セーブデータ.*dummy-format-v1.*有効/}).first().waitFor();
    await page.getByRole('button',{name:/セーブデータ.*dummy-format-v2/}).waitFor();
    await page.getByRole('button',{name:/月面の架空探検/}).waitFor();
    await page.getByRole('button',{name:/セーブステート.*星を巡る/}).waitFor();
    const invalid = await page.request.post(`http://127.0.0.1:${port}/api/action`,{
      data:{action:'online',value:'false'}
    });
    assert.equal(invalid.status(),400);
    assert.deepEqual(await invalid.json(),{error:'invalid_request'});
    await pad(1);
    await choose('設定');
    await heading('設定').waitFor();
    await choose(/模擬接続/);
    await waitText('模擬接続中');
    await key('b');
    await choose(/今すぐ同期/);
    await heading('今すぐ同期').waitFor();
    await choose(/セーブデータ/);
    await heading('同期前確認').waitFor();
    await choose('同期を開始');
    await heading('同期結果').waitFor();
    await waitText('同期・照合完了');
    await choose('ホームに戻る');
    await choose(/未解決競合/);
    await heading('未解決競合').waitFor();
    await choose(/星を巡る長い旅/);
    await heading('競合詳細').waitFor();
    const title=page.getByText(/星を巡る長い旅/);
    assert(await title.isVisible());
    assert(await title.evaluate(node=>node.scrollWidth<=node.clientWidth));
    const remote=(await page.locator('.version').nth(1).locator('code').innerText()).trim();
    await screenshot('cloud-sync-r4-conflict.png');
    await choose('端末版を採用');
    await heading('採用前確認').waitFor();
    await screenshot('cloud-sync-r5-adoption.png');
    await choose('確認して実行');
    await waitText('同期・照合完了');
    await choose('ホームに戻る');
    await choose(/未解決競合/);
    await waitText('未解決の競合はありません。');
    await key('b');
    await choose('旧版復元');
    await heading('旧版復元').waitFor();
    await choose(/セーブデータ/);
    await heading('復元できる旧版').waitFor();
    assert(await page.getByRole('button',{name:/game\.srm/}).count() >= 2);
    await choose(/game\.srm.*dummy-peer/);
    await heading('復元前確認').waitFor();
    await page.getByText(/採用版　選択した旧版/).waitFor();
    await page.getByText(/現行版は、反映前に保全/).waitFor();
    assert.equal(await page.locator('.version code').first().innerText(),remote);
    await screenshot('cloud-sync-r5-restore.png');
    await choose('確認して実行');
    await waitText('同期・照合完了');
    assert.equal(await page.evaluate(()=>document.querySelector('main').offsetWidth),640);
    assert.equal(await page.evaluate(()=>document.querySelector('main').offsetHeight),480);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollHeight),480);
    const localState = await (await page.request.get(`http://127.0.0.1:${port}/api/state`)).json();
    const enabled=localState.scopes.find(row=>row.enabled);
    const device=path.join(root,'s-'+enabled.id.slice(0,20),'devices','host-demo');
    await fs.writeFile(path.join(device,'files','game.srm'),'再起動試験用の架空保存');
    await fs.writeFile(flag,'1');
    await choose('ホームに戻る');
    await choose(/今すぐ同期/);
    await choose(/セーブデータ/);
    await choose('同期を開始');
    for(let i=0;i<100;i++){
      if(await fs.stat(started).then(()=>true,()=>false)) break;
      await new Promise(resolve=>setTimeout(resolve,40));
    }
    assert(await fs.stat(started));
    const pending = async () => JSON.parse(await fs.readFile(path.join(device,'pending'),'utf8')).payload;
    const operation = await pending();
    assert.match(operation,/^[0-9a-f]{32}$/);
    await stopHost();
    assert.equal(await pending(),operation);
    const resumed=await host(rclone,root);
    assert.equal(resumed.root,root);
    await page.goto(`http://127.0.0.1:${resumed.port}/`);
    await page.locator('.summary strong').filter({hasText:'復旧待ち'}).waitFor();
    await waitText('オフライン');
    await choose('設定');
    await choose(/模擬接続/);
    await waitText('模擬接続中');
    await key('b');
    await choose('エラー・復旧');
    await choose(/セーブデータ/);
    await heading('復旧の確認').waitFor();
    await waitText('処理ID '+operation);
    await choose('照合して復旧');
    await waitText('同期・照合完了');
    assert.equal(await pending(),null);
    const journal = JSON.parse(await fs.readFile(path.join(device,'transactions',operation,'journal'),'utf8'));
    assert.equal(journal.payload.phase,'complete');
    assert.deepEqual(errors,[]);
    console.log('PASS 640×480、物理ボタン相当、手動同期、競合採用、旧版復元、ホスト終了と同一ID復旧');
  } finally {
    if(browser) await browser.close();
    await stopHost();
    await fs.rm(fixture,{recursive:true,force:true});
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
