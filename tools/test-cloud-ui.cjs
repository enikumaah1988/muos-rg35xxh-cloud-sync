// 640×480 のホスト試作を、実際の隔離エンジンにつないで検証する。
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const readline = require('node:readline');
const path = require('node:path');

async function main() {
  const [rclone, screenshots] = process.argv.slice(2);
  assert(rclone && screenshots, 'rclone と画像の出力ディレクトリが必要です');
  const child = spawn(process.env.PYTHON || 'python', [
    path.join(__dirname, 'run-cloud-app.py'), '--rclone', rclone, '--port', '0'
  ], {stdio:['ignore','pipe','inherit']});
  let browser;
  try {
    const port = await new Promise((resolve,reject) => {
      const timer=setTimeout(()=>reject(Error('サーバーの起動待ち')),10000);
      const lines=readline.createInterface({input:child.stdout});
      lines.on('line',line=>{
        const match=line.match(/Cloud Sync host: (\d+)/);
        if(match){clearTimeout(timer);resolve(Number(match[1]));}
      });
      child.once('exit',code=>{clearTimeout(timer);reject(Error('サーバー終了 '+code));});
    });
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
    assert.deepEqual(errors,[]);
    console.log('PASS 640×480、長い日本語、Gamepad とキー、手動同期、競合採用、旧版復元');
  } finally {
    if(browser) await browser.close();
    const ended=new Promise(resolve=>child.once('exit',resolve));
    if(child.exitCode===null){child.kill('SIGINT');await ended;}
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
