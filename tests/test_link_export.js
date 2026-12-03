/* Run: node tests/test_link_export.js. Node 13 uses a native-crypto Web Crypto adapter. */
"use strict";
const assert = require("assert"), fs = require("fs"), vm = require("vm"), crypto = require("crypto"), util = require("util");
const context = {TextEncoder:util.TextEncoder, TextDecoder:util.TextDecoder,
  btoa:s => Buffer.from(s,"binary").toString("base64"), atob:s => Buffer.from(s,"base64").toString("binary"),
  crypto:crypto.webcrypto || {getRandomValues:array => crypto.randomFillSync(array), subtle:{
    importKey:async (_format, bytes) => bytes,
    deriveKey:async (options, material) => crypto.pbkdf2Sync(Buffer.from(material),Buffer.from(options.salt),options.iterations,32,"sha256"),
    encrypt:async (options, key, data) => {
      const cipher=crypto.createCipheriv("aes-256-gcm",key,Buffer.from(options.iv));
      return Buffer.concat([cipher.update(Buffer.from(data)),cipher.final(),cipher.getAuthTag()]);
    },
    decrypt:async (options, key, bytes) => {
      const data=Buffer.from(bytes), decipher=crypto.createDecipheriv("aes-256-gcm",key,Buffer.from(options.iv));
      decipher.setAuthTag(data.slice(-16));return Buffer.concat([decipher.update(data.slice(0,-16)),decipher.final()]);
    }
  }}};
vm.createContext(context);
const embeddedHelper = file => {
  const match = fs.readFileSync(file,"utf8").match(/<script id="link-export-code">([\s\S]*?)<\/script>/);
  assert(match, "Missing embedded export helper: " + file);
  return match[1];
};
const helper = embeddedHelper("tools/plaid-link.html");
assert.strictEqual(helper, embeddedHelper("tools/env-config-generator.html"), "Embedded helper copies must match");
vm.runInContext(helper,context);
const api=context.LinkExport;
const fixture={format:"plaid-firefly-link",version:1,environment:"sandbox",profile:"person-one",
  direct_profiles:{everyday:{fields:{description:"name"},tag_templates:["%ACCOUNT_ALIAS%"]}},items:[{
  key:"bank-one",access_token:"synthetic-test-token",account_aliases:{checking:"Daily"},
  accounts:{checking:{firefly_account_id:12,currency:"CAD",importer_profile:"checking-profile",direct_profile:"everyday"}},
  ignore_accounts:["ignored"],accounts_metadata:[{account_id:"checking",name:"Checking",balances:{iso_currency_code:"CAD"}},
    {account_id:"savings",name:"Savings",balances:{iso_currency_code:"USD"}},{account_id:"ignored",name:"Skip",balances:{}}]
}]};
async function main() {
  const plain=await api.read(JSON.stringify(fixture),"");
  assert.strictEqual(plain.items[0].accounts.checking.firefly_account_id,12);
  assert.strictEqual(plain.items[0].accounts.savings.currency,"USD");
  assert.strictEqual(plain.items[0].accounts.savings.firefly_account_id,undefined);
  assert.strictEqual(plain.items[0].accounts.ignored,undefined);
  const password="test password with enough entropy";
  const encrypted=await api.encrypt(fixture,password), again=await api.encrypt(fixture,password);
  assert(!JSON.stringify(encrypted).includes("synthetic-test-token"));
  assert.notStrictEqual(encrypted.salt,again.salt);assert.notStrictEqual(encrypted.iv,again.iv);
  assert.strictEqual(JSON.stringify(await api.read(JSON.stringify(encrypted),password)),JSON.stringify(plain));
  await assert.rejects(api.read(JSON.stringify(encrypted),"incorrect password"),/Cannot decrypt/);
  const tampered={...encrypted,ciphertext:"AAAA"+encrypted.ciphertext.slice(4)};
  await assert.rejects(api.read(JSON.stringify(tampered),password),/Cannot decrypt/);
  await assert.rejects(api.read(JSON.stringify({...encrypted,iterations:1}),password),/Unsupported/);
  await assert.rejects(api.encrypt(fixture,"short"),/at least 12/);
  await assert.rejects(api.read("not JSON",""),/complete JSON/);
  await assert.rejects(api.read(JSON.stringify({...fixture,items:[fixture.items[0],fixture.items[0]]}),""),/duplicate/);
  const large={...fixture,padding:"x".repeat(200000)};
  assert.strictEqual((await api.read(JSON.stringify(await api.encrypt(large,password)),password)).items.length,1);

  // Exercise the configurator's actual import handler, with DOM boundary stubs.
  const elements={};let listener;
  for(const id of ["import-link-export","link-export-input","link-export-password","load-status","include-legacy"]) elements[id]={value:"",textContent:"",addEventListener:(_event,fn)=>{listener=fn;}};
  let cleared=0,banks=[],runtime;
  const directProfiles = {value:""};
  Object.assign(context,{document:{getElementById:id=>elements[id],querySelector:()=>directProfiles},bankList:{querySelectorAll:()=>[],replaceChildren:()=>{cleared++;banks=[];}},
    addBank:bank=>banks.push(bank),loadRuntimeSettings:settings=>{runtime=settings;},showToast:()=>{},addLog:()=>{},text:()=>""});
  const html=fs.readFileSync("tools/env-config-generator.html","utf8");
  const start=html.indexOf('document.getElementById("import-link-export").addEventListener');
  const end=html.indexOf('document.getElementById("load-existing").addEventListener',start);
  vm.runInContext(html.slice(start,end),context);
  elements["link-export-input"].value=JSON.stringify(encrypted);elements["link-export-password"].value=password;
  await listener();assert.strictEqual(cleared,1);assert.strictEqual(banks[0].accounts.length,2);
  assert.strictEqual(banks[0].accounts[0].directProfile,"everyday");
  assert.strictEqual(banks[0].accounts[0].alias,"Daily");
  assert.deepStrictEqual(JSON.parse(directProfiles.value),fixture.direct_profiles);
  assert.strictEqual(banks[0].plaidAccounts[1].name,"Savings");assert.strictEqual(runtime.PLAID_ENV,"sandbox");
  assert.strictEqual(elements["include-legacy"].checked,true);
  assert.strictEqual(elements["link-export-password"].value,"");assert.strictEqual(elements["link-export-input"].value,"");
  elements["link-export-input"].value=JSON.stringify(encrypted);elements["link-export-password"].value="wrong";
  await listener();assert.strictEqual(cleared,1);assert(/Cannot decrypt/.test(elements["load-status"].textContent));
  console.log("PASS: JSON normalization, authenticated encryption, wrong-password/tamper rejection, large export, and configurator import.");
}
main().catch(error=>{console.error(error);process.exitCode=1;});
