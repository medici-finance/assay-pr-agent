import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import {spawn, spawnSync} from "node:child_process";
import {MATCHER_SYSTEM_PROMPT, parseMatcherResponse} from "./scripts/eval/matcher.ts";
import {renderMatcherFinding, renderJudgeSystemPrompt} from "./scripts/eval/prompt-format.ts";
import {candidateIdentityProblem} from "./scripts/eval/input-validation.ts";
import {resolveForScoring} from "./scripts/lib/match-types.ts";
import {prKey} from "./scripts/lib/types.ts";

const root=process.argv[2], sanity=process.argv.includes("--first");
const manifest=JSON.parse(fs.readFileSync(path.join(root,"manifest.json"),"utf8"));
const pause=(ms:number)=>new Promise(ok=>setTimeout(ok,ms));
const read=(p:string)=>JSON.parse(fs.readFileSync(p,"utf8"));
const digest=(raw:Buffer)=>crypto.createHash("sha256").update(raw).digest("hex");
function readIfPresent(p:string):Buffer|null {
  try {
    return fs.readFileSync(p);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
}
function save(p:string,data:any) {
  fs.mkdirSync(path.dirname(p),{recursive:true});
  fs.writeFileSync(p+".pending",JSON.stringify(data,null,2)+"\n");
  fs.renameSync(p+".pending",p);
}
async function ask(prompt:string):Promise<any> {
  const fingerprint=crypto.createHash("sha256").update(prompt).digest("hex");
  const cache=path.join(root,"judge","gpt-6.2-sol",fingerprint+".json");
  if (fs.existsSync(cache)) return read(cache);
  const response=await new Promise<string>((ok,bad)=>{
    const child=spawn("python3",[path.join(root,"judge_call.py")],{stdio:["pipe","pipe","inherit"]});
    let output="";
    child.stdout.on("data",b=>{output+=b;});
    child.on("error",bad);
    child.on("close",code=>code===0?ok(output):bad(new Error("Codex judge exit "+code)));
    child.stdin.end(prompt);
  });
  const result=JSON.parse(response);
  save(path.join(root, "judge-attempts", crypto.randomUUID()+".json"), {
    fingerprint, model: "gpt-6.2-sol", usage: result.usage, failed: Boolean(result.failed),
    metering: ["input_tokens","output_tokens"].every(k=>Number.isInteger(result.usage?.[k])) ? "reported" : "incomplete"
  });
  if (result.failed) throw Error("Codex judge failed; see attempt receipt");
  return { ...result, cache };
}
async function grade(tier:string,key:string,raw:Buffer,candidate_sha256:string) {
  const dir=path.join(root,tier);
  const candidate = JSON.parse(raw.toString("utf8"));
  const golden=read(path.join("golden",key+".json"));
  if(candidateIdentityProblem(candidate.pr,golden.pr)||prKey(candidate.pr)!==key) throw Error("PR identity mismatch");
  const cf=candidate.findings, gf=golden.findings;
  const mapping=cf.map((_:any,i:number)=>({candidate_index:i,matched_golden_indices:[] as number[]}));
  const system=renderJudgeSystemPrompt(MATCHER_SYSTEM_PROMPT);
  let history="";
  for(const file of new Set(cf.map((r:any)=>r.file))){
    const ci=cf.flatMap((r:any,i:number)=>r.file===file?[i]:[]);
    const gi=gf.flatMap((r:any,i:number)=>r.file===file?[i]:[]);
    for(let a=0;a<ci.length;a+=10) for(let b=0;b<gi.length;b+=10){
      const cs=ci.slice(a,a+10),gs=gi.slice(b,b+10);
      const turn="## Candidate findings\n"+cs.map((i:number,j:number)=>renderMatcherFinding("candidate",cf[i],j)).join("\n")
        +"\n\n## Golden findings\n"+gs.map((i:number,j:number)=>renderMatcherFinding("golden",gf[i],j)).join("\n");
      const result=await ask(system+"\n"+history+"\n"+turn);
      const matches=parseMatcherResponse(result.answer,cs.length,gs.length);
      if(result.cache) save(result.cache,{answer:result.answer,usage:result.usage});
      for(const row of matches) mapping[cs[row.candidate_index]].matched_golden_indices.push(...row.matched_golden_indices.map(i=>gs[i]));
      history+="\nPrevious comparison:\n"+turn+"\nPrevious answer:\n"+result.answer+"\nEnd of previous comparison.\n";
    }
  }
  const resolved=resolveForScoring(mapping,gf.length);
  const strata:Record<string,any>={};
  for(const severity of ["all","high","medium","low"]){
    const isIn=(i:number)=>severity==="all"||gf[i].severity===severity;
    const gold=gf.map((_:any,i:number)=>i).filter((i:number)=>isIn(i)&&gf[i].tp_fp==="tp");
    const refs=[...resolved.matchedToGolden.values()].filter(isIn);
    strata[severity]={goldenTP:gold.length,coveredTP:gold.filter((i:number)=>resolved.coveredGolden.has(i)).length,matched:refs.length,matchedTP:refs.filter(i=>gf[i].tp_fp==="tp").length};
  }
  save(path.join(dir,"grounded",key+".json"),{key,tier,candidate_sha256,model:"gpt-6.2-sol",judge:"Codex GPT-6.2 Sol (ChatGPT subscription)",scope:"grounded",findings:cf.length,unmatched:resolved.unmatched.size,strata,mapping});
}
const tasks=manifest.flatMap((p:any)=>["regular","max"].map(tier=>({key:prKey(p),tier}))).slice(0,sanity?2:438);
if (process.argv.includes("--check")) {
  if (manifest.length !== 219 || new Set(manifest.map(prKey)).size !== 219) throw Error("Invalid roster");
  for (const pr of manifest) {
    const golden = read(path.join("golden", prKey(pr) + ".json"));
    if (candidateIdentityProblem(pr, golden.pr)) throw Error("Golden PR identity mismatch");
  }
  console.log("Verified 219 frozen PR identities and golden references; no model calls.");
  process.exit(0);
}
const lockFd = Number(process.env.ASSAY_MATCH_LOCK_FD);
if (!Number.isInteger(lockFd) || fs.fstatSync(lockFd).ino !== fs.statSync(path.join(root, "judge.lock")).ino)
  throw Error("Start grading through judge.py so only one matcher can spend on this run");
const pinPath=path.join(root,"assay-pin.json");
const pinned=readIfPresent(pinPath)!==null;
const validator = process.env.ASSAY_MATCH_VALIDATOR;
if (pinned && !validator) throw Error("Run pinned grading through the current judge.py");
type Verification = {candidateHash:string; pinHash:string; receiptPath:string; receiptHash:string};
const verifications=new Map<string,Verification>();
function bytesMatch(file:string,hash:string):boolean {
  const raw=readIfPresent(file);
  return raw!==null && digest(raw)===hash;
}
function verifyPinned(tier:string,key:string,raw:Buffer,candidateHash:string) {
  const id=tier+"/"+key;
  const prior=verifications.get(id);
  // The verifier identifies the exact receipt and pin bytes it accepted.
  if (prior?.candidateHash===candidateHash && bytesMatch(pinPath,prior.pinHash)
      && bytesMatch(prior.receiptPath,prior.receiptHash)) return;
  const result=spawnSync("python3",[validator!,root,tier,key],{input:raw,encoding:"utf8",stdio:["pipe","pipe","inherit"]});
  if (result.status!==0) throw Error("Candidate verification failed for "+tier+" "+key);
  const verified:Verification=JSON.parse(result.stdout);
  if (verified.candidateHash!==candidateHash) throw Error("Candidate verification failed for "+tier+" "+key);
  verifications.set(id,verified);
}
for(;;){
  let missing=false;
  let graded=false;
  // Read each candidate on its own turn; an earlier judge call can take a while.
  for (const {tier,key} of tasks) {
    const dir=path.join(root,tier);
    const scorePath=path.join(dir,"grounded",key+".json");
    const raw=readIfPresent(path.join(dir,"findings",key+".json"));
    if (raw===null) {
      if (!pinned && fs.existsSync(scorePath)) continue;
      missing=true;
      continue;
    }
    const candidateHash=digest(raw);
    if (pinned) verifyPinned(tier,key,raw,candidateHash);
    const saved=readIfPresent(scorePath);
    if (saved!==null) {
      const savedHash=JSON.parse(saved.toString("utf8")).candidate_sha256;
      if (savedHash===candidateHash || (!pinned && savedHash===undefined)) continue;
    }
    await grade(tier,key,raw,candidateHash);
    console.log("Scored",tier,key);
    graded=true;
  }
  // An earlier candidate may have changed while a later one was graded.
  if (graded) continue;
  if (!missing) break;
  if (!process.argv.includes("--follow")) throw Error("Missing reviews; finish run.py or use --follow");
  await pause(10000);
}
