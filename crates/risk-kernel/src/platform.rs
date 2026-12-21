//! #382 #381 #378 #377 #374 #373 #384 #383 #397 #388 #395 #396 #393 #391 #389 #392 #386
//! Deterministic platform-hardening primitives in Rust. std-only, fail-closed.
//! Does NOT submit or route orders; live execution stays disabled.
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

pub fn historical_var(returns: &[f64], confidence: f64) -> Option<f64> {
    // Non-finite returns are rejected, never sorted (partial_cmp on NaN
    // would panic on unwrap).
    if returns.is_empty() || returns.iter().any(|v| !v.is_finite())
        || !(0.0 < confidence && confidence < 1.0) { return None; }
    let mut r = returns.to_vec(); r.sort_by(|a,b| a.partial_cmp(b).unwrap());
    let idx = ((1.0 - confidence) * (r.len() - 1) as f64).floor() as usize;
    Some(-r[idx])
}
pub fn historical_es(returns: &[f64], confidence: f64) -> Option<f64> {
    if returns.is_empty() || returns.iter().any(|v| !v.is_finite())
        || !(0.0 < confidence && confidence < 1.0) { return None; }
    let mut r = returns.to_vec(); r.sort_by(|a,b| a.partial_cmp(b).unwrap());
    let k = ((1.0 - confidence) * r.len() as f64).ceil().max(1.0) as usize;
    Some(-r[..k].iter().sum::<f64>() / k as f64)
}
pub fn stress_scenarios(positions: &HashMap<String,f64>, shocks: &HashMap<String,f64>) -> f64 {
    shocks.iter().map(|(s,sh)| positions.get(s).copied().unwrap_or(0.0)*sh).sum()
}
pub fn psi(base: &[f64], cur: &[f64], bins: usize) -> f64 {
    if base.len() != cur.len() || base.is_empty() || bins < 2 { return 0.0; }
    let lo = base.iter().chain(cur).cloned().fold(f64::INFINITY,f64::min);
    let hi = base.iter().chain(cur).cloned().fold(f64::NEG_INFINITY,f64::max);
    if hi <= lo { return 0.0; }
    let w = (hi - lo)/bins as f64;
    let hist = |a: &[f64]| -> Vec<f64> {
        let mut h = vec![0.0f64; bins];
        for v in a { let i = (((v-lo)/w) as usize).min(bins-1); h[i]+=1.0; }
        for c in h.iter_mut() { *c /= a.len() as f64; }
        h
    };
    let (pb,pc) = (hist(base),hist(cur));
    pb.iter().zip(&pc).map(|(b,c)| { let b=b.max(1e-6); let c=c.max(1e-6); (c-b)*(c/b).ln() }).sum()
}
pub fn drift_verdict(p: f64) -> &'static str { if p<0.1 {"stable"} else if p<0.25 {"moderate"} else {"significant"} }
pub fn tca_impact(qty: f64, adv: f64, sigma: f64, k: f64) -> Option<f64> {
    if adv <= 0.0 { return None; }
    Some(k*sigma*((qty.max(0.0)/adv).sqrt()))
}
pub fn brinson(wp:&BTreeMap<String,f64>,wb:&BTreeMap<String,f64>,rp:&BTreeMap<String,f64>,rb:&BTreeMap<String,f64>) -> (f64,f64,f64) {
    let total_b: f64 = wb.iter().map(|(s,wi)| wi*rb.get(s).copied().unwrap_or(0.0)).sum();
    let (mut a,mut se,mut in_)=(0.0,0.0,0.0);
    for (s,wpi) in wp {
        let wbi=wb.get(s).copied().unwrap_or(0.0); let rpi=rp.get(s).copied().unwrap_or(0.0); let rbi=rb.get(s).copied().unwrap_or(0.0);
        a+=(wpi-wbi)*(rbi-total_b); se+=wbi*(rpi-rbi); in_+=(wpi-wbi)*(rpi-rbi);
    }
    (a,se,in_)
}
pub fn amihud(returns:&[f64],volumes:&[f64]) -> f64 {
    if returns.len()!=volumes.len()||returns.is_empty(){return 0.0;}
    let v:Vec<f64>=returns.iter().zip(volumes).filter(|(_,vol)|**vol>0.0).map(|(r,vol)|r.abs()/vol).collect();
    if v.is_empty(){0.0}else{v.iter().sum::<f64>()/v.len() as f64}
}
pub fn resolve_signals(signals:&[(i32,f64)]) -> (f64,&'static str) {
    if signals.is_empty(){return (0.0,"abstain");}
    let score: f64=signals.iter().map(|(d,c)|(*d as f64)*c).sum();
    let total: f64=signals.iter().map(|(_,c)|c).sum::<f64>().max(1.0);
    let net=score/total;
    (net, if net>0.0 {"buy"} else if net<0.0 {"sell"} else {"abstain"})
}
pub fn lineage_hash(name:&str,transform:&str) -> String {
    let mut h:u64=0xcbf29ce484222325;
    for b in name.as_bytes().iter().chain(transform.as_bytes().iter()){ h^=*b as u64; h=h.wrapping_mul(0x100000001b3); }
    format!("{:016x}",h)
}
pub fn reconcile_diff(a:&BTreeMap<String,f64>,b:&BTreeMap<String,f64>) -> (Vec<String>,Vec<String>,Vec<String>) {
    let ka:BTreeSet<String>=a.keys().cloned().collect();
    let kb:BTreeSet<String>=b.keys().cloned().collect();
    let only_a:Vec<String>=ka.difference(&kb).cloned().collect();
    let only_b:Vec<String>=kb.difference(&ka).cloned().collect();
    let conflict:Vec<String>=ka.intersection(&kb).filter(|k|a[*k]!=b[*k]).cloned().collect();
    (only_a,only_b,conflict)
}
pub struct ReplayGuard{seen:HashSet<String>}
impl ReplayGuard{
    pub fn new()->Self{Self{seen:HashSet::new()}}
    pub fn admit(&mut self,id:&str)->bool{ if id.is_empty()||id.len()>128{return false;} self.seen.insert(id.to_string()) }
}
pub fn risk_budget(strategies:&[(String,f64)],total:f64,max_weight:f64) -> (HashMap<String,f64>,bool) {
    // Cap is a ceiling: allocations are min(share, max_weight) * total and
    // are never renormalized back above the cap. Invalid input allocates
    // nothing (fail-closed).
    let invalid = strategies.is_empty() || !total.is_finite() || total<=0.0
        || !max_weight.is_finite() || max_weight<=0.0 || max_weight>1.0
        || strategies.iter().any(|(id,share)| id.trim().is_empty()
            || !share.is_finite() || *share<0.0)
        || strategies.iter().map(|(_,share)| share).sum::<f64>() > 1.0+1e-9;
    if invalid { return (HashMap::new(), false); }
    let mut out=HashMap::new(); let mut capped=false;
    for (id,share) in strategies {
        if out.contains_key(id) { return (HashMap::new(), false); }
        if *share>max_weight { capped=true; }
        out.insert(id.clone(), share.min(max_weight)*total);
    }
    (out,capped)
}
pub fn strategy_transition(state:&str,target:&str,backtest:bool,risk:bool) -> (bool,&'static str) {
    if target=="live"{ return (false,"live_execution_disabled"); }
    // Promotion is draft -> backtest -> shadow -> paper; paper/shadow may
    // roll back. Direct backtest -> paper skips shadow and is illegal.
    let ok = match state {
        "draft"=>matches!(target,"backtest"|"retired"),
        "backtest"=>matches!(target,"shadow"|"retired"),
        "shadow"=>matches!(target,"paper"|"backtest"|"retired"),
        "paper"=>matches!(target,"shadow"|"backtest"|"retired"),
        _=>false };
    if !ok { return (false,"illegal_transition"); }
    if target=="shadow" && state=="backtest" && !backtest { return (false,"gate_not_passed"); }
    if target=="paper" && !(backtest&&risk){ return (false,"gate_not_passed"); }
    (true,"ok")
}
pub fn clock_evaluate(offset_ms:f64,max_ms:f64) -> (&'static str,bool) {
    let healthy=offset_ms.is_finite() && max_ms.is_finite() && max_ms>0.0
        && offset_ms.abs()<=max_ms;
    (if healthy{"healthy"}else{"degraded"},!healthy)
}
pub fn quality_score(values:&[f64],fresh:&[bool],z:usize) -> bool {
    if values.is_empty() || fresh.is_empty() || z==0
        || values.iter().any(|v| !v.is_finite()){return false;}
    let mean=values.iter().sum::<f64>()/values.len() as f64;
    let var=values.iter().map(|v|(v-mean).powi(2)).sum::<f64>()/values.len() as f64;
    let std=var.sqrt().max(1e-9);
    let outliers=values.iter().filter(|v|((*v-mean).abs()/std)>z as f64).count();
    let fresh_ratio=fresh.iter().filter(|f|**f).count() as f64/fresh.len() as f64;
    outliers==0 && fresh_ratio>=0.95
}
pub fn secrets_audit(env:&HashMap<String,String>,required:&[&str]) -> Vec<String> {
    // Missing, blank and placeholder values are all reported; values
    // themselves are never returned.
    required.iter().filter(|k| match env.get(**k) {
        None => true,
        Some(v) => { let t=v.trim().to_lowercase();
            t.is_empty() || matches!(t.as_str(),
                "secret"|"password"|"changeme"|"placeholder"|"sample"
                |"example"|"todo"|"test"|"none"|"null"|"dummy")
            || t.starts_with("changeme") || t.starts_with("placeholder")
            || t.starts_with("replace") || t.starts_with("your-") }
    }).map(|k|k.to_string()).collect()
}
pub fn iam_can(grants:&[&str],required:&str) -> bool {
    !required.trim().is_empty() && grants.contains(&required)
}
pub fn deploy_gate(current:&str,target:&str,pinned:bool,rollback:bool) -> (bool,&'static str) {
    if current.trim().is_empty() || target.trim().is_empty(){return (false,"invalid_version");}
    if !pinned{return (false,"unpinned_actions");}
    if target==current{return (false,"no_change");}
    if !rollback{return (false,"rollback_unavailable");}
    (true,"ok")
}
pub fn compliance_review(events:&[(i64,&str)],cancel_thr:f64,burst:i64) -> Vec<&'static str> {
    let mut flags:Vec<&'static str>=vec![];
    // Empty evidence is never "clear".
    if events.is_empty(){return vec!["insufficient_evidence"];}
    if !cancel_thr.is_finite() || !(0.0..=1.0).contains(&cancel_thr) || burst<0 {
        return vec!["invalid_input"];
    }
    let cancels=events.iter().filter(|(_,t)|*t=="cancel").count();
    if cancels as f64/events.len() as f64 > cancel_thr { flags.push("high_cancel_ratio"); }
    let mut ts:Vec<i64>=events.iter().map(|(t,_)|*t).collect(); ts.sort();
    // Burst = 5 events inside one window, not any adjacent pair.
    if ts.windows(5).any(|w|w[4]-w[0]<=burst){ flags.push("burst"); }
    flags
}
#[cfg(test)]
mod tests {
    use super::*;
    fn mf(pairs:&[(&str,f64)])->HashMap<String,f64>{pairs.iter().map(|(k,v)|(k.to_string(),*v)).collect()}
    fn ms(pairs:&[(&str,&str)])->HashMap<String,String>{pairs.iter().map(|(k,v)|(k.to_string(),v.to_string())).collect()}
    fn bm(pairs:&[(&str,f64)])->BTreeMap<String,f64>{pairs.iter().map(|(k,v)|(k.to_string(),*v)).collect()}
    #[test] fn var_es(){let r=[-0.05,-0.02,0.01,0.03,0.04,-0.01,0.02,-0.03,0.0,0.05];
        assert!(historical_es(&r,0.95).unwrap()>=historical_var(&r,0.95).unwrap());
        assert!(historical_var(&[f64::NAN,0.01],0.95).is_none());
        assert!(historical_es(&[f64::INFINITY,0.01],0.95).is_none());}
    #[test] fn stress(){assert_eq!(stress_scenarios(&mf(&[("BTC",100.0)]),&mf(&[("BTC",-0.1)])),-10.0);}
    #[test] fn psi_zero(){assert!(psi(&[1.,2.,3.,4.,5.],&[1.,2.,3.,4.,5.],10)<0.01);}
    #[test] fn tca(){assert!(tca_impact(1000.0,100000.0,0.02,0.5).unwrap()>0.0);}
    #[test] fn brinson(){let (a,s,i)=super::brinson(&bm(&[("A",0.6),("B",0.4)]),&bm(&[("A",0.5),("B",0.5)]),&bm(&[("A",0.1),("B",0.02)]),&bm(&[("A",0.08),("B",0.05)]));
        // Components sum to total active return (0.068 - 0.065), not zero.
        assert!((a-0.003).abs()<1e-9&&(s+0.005).abs()<1e-9&&(i-0.005).abs()<1e-9);
        assert!(((a+s+i)-0.003).abs()<1e-9);}
    #[test] fn amihud(){assert!(super::amihud(&[0.01,0.02],&[100.0,200.0])>0.0);}
    #[test] fn signals(){assert_eq!(resolve_signals(&[(1,0.8),(-1,0.2)]).1,"buy");}
    #[test] fn lineage(){assert_eq!(lineage_hash("f","log").len(),16);}
    #[test] fn reconcile(){let (oa,ob,cf)=reconcile_diff(&bm(&[("a",1.0)]),&bm(&[("a",2.0),("b",3.0)]));
        assert_eq!(ob,vec!["b".to_string()]);assert_eq!(cf,vec!["a".to_string()]);assert!(oa.is_empty());}
    #[test] fn replay(){let mut g=ReplayGuard::new();assert!(g.admit("m1")&&!g.admit("m1"));}
    #[test] fn budget(){let (alloc,capped)=risk_budget(&[("a".into(),0.6),("b".into(),0.4)],1000.0,0.4);
        // Cap is a ceiling: 400+400, never renormalized to 500+500.
        assert!(capped&&(alloc.values().sum::<f64>()-800.0).abs()<1e-9);
        assert!(risk_budget(&[("a".into(),f64::NAN)],1000.0,0.4).0.is_empty());
        assert!(risk_budget(&[("a".into(),0.5),("a".into(),0.5)],1000.0,0.4).0.is_empty());}
    #[test] fn lifecycle(){assert!(!strategy_transition("backtest","paper",true,true).0);
        assert!(strategy_transition("backtest","shadow",true,false).0);
        assert!(strategy_transition("shadow","paper",true,true).0);
        assert!(strategy_transition("paper","shadow",false,false).0);
        assert!(!strategy_transition("draft","live",true,true).0);}
    #[test] fn clock(){assert_eq!(clock_evaluate(10.0,250.0),("healthy",false));
        assert_eq!(clock_evaluate(500.0,250.0),("degraded",true));
        assert_eq!(clock_evaluate(f64::NAN,250.0),("degraded",true));}
    #[test] fn quality(){assert!(quality_score(&[1.0;10],&[true;10],4));
        assert!(!quality_score(&[f64::NAN;10],&[true;10],4));
        assert!(!quality_score(&[1.0;10],&[],4));}
    #[test] fn secrets(){assert_eq!(secrets_audit(&ms(&[("A","x")]),&["A","B"]),vec!["B".to_string()]);
        assert_eq!(secrets_audit(&ms(&[("A","changeme"),("B","  ")]),&["A","B"]).len(),2);}
    #[test] fn iam(){assert!(iam_can(&["reader"],"reader")&&!iam_can(&[],"admin"));}
    #[test] fn deploy(){assert!(!deploy_gate("1.0","1.1",false,false).0);
        assert_eq!(deploy_gate("1.0","1.1",true,false),(false,"rollback_unavailable"));
        assert_eq!(deploy_gate("","1.1",true,true),(false,"invalid_version"));
        assert_eq!(deploy_gate("1.0","1.1",true,true),(true,"ok"));}
    #[test] fn compliance(){let ev:[(i64,&str);6]=[(0,"cancel"),(1,"cancel"),(2,"cancel"),(3,"cancel"),(4,"cancel"),(10,"submit")];
        assert!(compliance_review(&ev,0.8,1).contains(&"high_cancel_ratio"));
        assert_eq!(compliance_review(&[],0.8,1),vec!["insufficient_evidence"]);
        let calm:[(i64,&str);3]=[(0,"submit"),(1,"submit"),(10,"submit")];
        assert!(compliance_review(&calm,0.8,1).is_empty());}
}
