//! #382 #381 #378 #377 #374 #373 #384 #383 #397 #388 #395 #396 #393 #391 #389 #392 #386
//! Deterministic platform-hardening primitives in Rust. std-only, fail-closed.
//! Does NOT submit or route orders; live execution stays disabled.
//!
//! Semantics mirror the hardened Python reference in
//! `services/quant-api/src/osiris_api/research_lab/`: where Python raises
//! `ValueError` on invalid input, these infallible signatures return the
//! fail-closed sentinel for the quantity (infinite drift/illiquidity,
//! negative-infinite stress P&L, abstain, NaN attribution) instead of a
//! benign-looking 0.0/NaN that threshold checks would wave through.
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

pub fn historical_var(returns: &[f64], confidence: f64) -> Option<f64> {
    // Non-finite returns are rejected, never sorted. total_cmp (not
    // partial_cmp().unwrap()) so sorting can never panic on any input.
    if returns.is_empty() || returns.iter().any(|v| !v.is_finite())
        || !(0.0 < confidence && confidence < 1.0) { return None; }
    let mut r = returns.to_vec(); r.sort_by(|a,b| a.total_cmp(b));
    let idx = ((1.0 - confidence) * (r.len() - 1) as f64).floor() as usize;
    Some(-r[idx])
}
pub fn historical_es(returns: &[f64], confidence: f64) -> Option<f64> {
    if returns.is_empty() || returns.iter().any(|v| !v.is_finite())
        || !(0.0 < confidence && confidence < 1.0) { return None; }
    let mut r = returns.to_vec(); r.sort_by(|a,b| a.total_cmp(b));
    let k = ((1.0 - confidence) * r.len() as f64).ceil().max(1.0) as usize;
    // Tail sum can overflow to -inf for extreme finite returns; an
    // infinite ES must not reach a `es > limit` comparison as a pass.
    let es = -r[..k].iter().sum::<f64>() / k as f64;
    es.is_finite().then_some(es)
}
pub fn stress_scenarios(positions: &HashMap<String,f64>, shocks: &HashMap<String,f64>) -> f64 {
    // Invalid evidence is the worst scenario, never 0/NaN: NaN compares
    // false against every loss limit and would read as "no breach".
    let invalid = positions.is_empty() || shocks.is_empty()
        || positions.values().any(|v| !v.is_finite())
        || shocks.values().any(|v| !v.is_finite() || *v < -1.0);
    if invalid { return f64::NEG_INFINITY; }
    let pnl: f64 = shocks.iter().map(|(s,sh)| positions.get(s).copied().unwrap_or(0.0)*sh).sum();
    if pnl.is_finite() { pnl } else { f64::NEG_INFINITY }
}
pub fn psi(base: &[f64], cur: &[f64], bins: usize) -> f64 {
    // Samples may differ in size (each histogram is normalised), matching
    // research_lab/drift.py. Invalid input is infinite drift: returning
    // 0.0 here previously labelled NaN/inf-contaminated or mismatched
    // samples "stable". Bins are capped so untrusted input cannot force
    // a huge allocation.
    if base.is_empty() || cur.is_empty() || !(2..=10_000).contains(&bins)
        || base.iter().chain(cur).any(|v| !v.is_finite()) { return f64::INFINITY; }
    let lo = base.iter().chain(cur).cloned().fold(f64::INFINITY,f64::min);
    let hi = base.iter().chain(cur).cloned().fold(f64::NEG_INFINITY,f64::max);
    if hi <= lo { return 0.0; }
    let w = (hi - lo)/bins as f64;
    if !w.is_finite() || w <= 0.0 { return f64::INFINITY; }
    let hist = |a: &[f64]| -> Vec<f64> {
        let mut h = vec![0.0f64; bins];
        for v in a { let i = (((v-lo)/w) as usize).min(bins-1); h[i]+=1.0; }
        for c in h.iter_mut() { *c /= a.len() as f64; }
        h
    };
    let (pb,pc) = (hist(base),hist(cur));
    pb.iter().zip(&pc).map(|(b,c)| { let b=b.max(1e-6); let c=c.max(1e-6); (c-b)*(c/b).ln() }).sum()
}
pub fn drift_verdict(p: f64) -> &'static str {
    if !p.is_finite() || p < 0.0 { "significant" }
    else if p<0.1 {"stable"} else if p<0.25 {"moderate"} else {"significant"}
}
pub fn tca_impact(qty: f64, adv: f64, sigma: f64, k: f64) -> Option<f64> {
    // research_lab/tca.py raises unless qty>0, adv>0, sigma>=0, k>=0, all
    // finite. Previously qty=NaN yielded Some(0.0) (f64::max ignores NaN)
    // and negative sigma yielded negative impact.
    if ![qty, adv, sigma, k].iter().all(|v| v.is_finite())
        || qty <= 0.0 || adv <= 0.0 || sigma < 0.0 || k < 0.0 { return None; }
    let impact = k*sigma*(qty/adv).sqrt();
    impact.is_finite().then_some(impact)
}
pub fn brinson(wp:&BTreeMap<String,f64>,wb:&BTreeMap<String,f64>,rp:&BTreeMap<String,f64>,rb:&BTreeMap<String,f64>) -> (f64,f64,f64) {
    // Mirrors research_lab/attribution.py: union of segments (a
    // benchmark-only segment still contributes allocation), weights sum
    // to 1, and a missing return for a weighted segment is missing data,
    // not 0.0. Invalid input returns NaNs so no identity check passes.
    let invalid = wp.is_empty() || wb.is_empty()
        || [wp, wb, rp, rb].iter().any(|m| m.values().any(|v| !v.is_finite()))
        || (wp.values().sum::<f64>() - 1.0).abs() > 1e-6
        || (wb.values().sum::<f64>() - 1.0).abs() > 1e-6
        || wp.iter().any(|(s,w)| *w != 0.0 && !rp.contains_key(s))
        || wb.iter().any(|(s,w)| *w != 0.0 && !rb.contains_key(s));
    if invalid { return (f64::NAN, f64::NAN, f64::NAN); }
    let segments: BTreeSet<&String> = wp.keys().chain(wb.keys()).collect();
    let total_b: f64 = segments.iter().map(|s| wb.get(*s).copied().unwrap_or(0.0)*rb.get(*s).copied().unwrap_or(0.0)).sum();
    let (mut a,mut se,mut in_)=(0.0,0.0,0.0);
    for s in segments {
        let wpi=wp.get(s).copied().unwrap_or(0.0);
        let wbi=wb.get(s).copied().unwrap_or(0.0); let rpi=rp.get(s).copied().unwrap_or(0.0); let rbi=rb.get(s).copied().unwrap_or(0.0);
        a+=(wpi-wbi)*(rbi-total_b); se+=wbi*(rpi-rbi); in_+=(wpi-wbi)*(rpi-rbi);
    }
    // Finite inputs can still overflow (return spread near f64::MAX):
    // an inf component could pass a `> threshold` breach comparison,
    // so overflow is the same NaN fail-closed sentinel as bad input.
    if a.is_finite() && se.is_finite() && in_.is_finite() { (a,se,in_) }
    else { (f64::NAN, f64::NAN, f64::NAN) }
}
pub fn amihud(returns:&[f64],volumes:&[f64]) -> f64 {
    // Invalid/no data is infinite illiquidity, not 0.0 (perfectly liquid).
    if returns.len()!=volumes.len()||returns.is_empty()
        || returns.iter().chain(volumes).any(|v| !v.is_finite())
        || volumes.iter().any(|v| *v < 0.0) { return f64::INFINITY; }
    let v:Vec<f64>=returns.iter().zip(volumes).filter(|(_,vol)|**vol>0.0).map(|(r,vol)|r.abs()/vol).collect();
    if v.is_empty(){f64::INFINITY}else{
        let mean=v.iter().sum::<f64>()/v.len() as f64;
        if mean.is_finite() { mean } else { f64::INFINITY }
    }
}
pub fn resolve_signals(signals:&[(i32,f64)]) -> (f64,&'static str) {
    // Direction must be -1/0/1 and confidence finite in [0,1]
    // (research_lab/signals.py). Previously a negative confidence
    // inverted the vote and direction=100 produced net=80.
    if signals.is_empty()
        || signals.iter().any(|(d,c)| !matches!(d,-1|0|1) || !c.is_finite() || !(0.0..=1.0).contains(c)) {
        return (0.0,"abstain");
    }
    let score: f64=signals.iter().map(|(d,c)|(*d as f64)*c).sum();
    let total: f64=signals.iter().map(|(_,c)|c).sum();
    let net=if total>0.0 {score/total} else {0.0};
    (net, if net>0.0 {"buy"} else if net<0.0 {"sell"} else {"abstain"})
}
pub fn lineage_hash(name:&str,transform:&str) -> String {
    // Length-prefixed fields: plain concatenation made ("ab","c") and
    // ("a","bc") collide. FNV-1a is a checksum, not a cryptographic
    // hash and not the Python SHA-256 feature_hash; do not use it as
    // tamper evidence.
    let mut h:u64=0xcbf29ce484222325;
    let mut mix=|bytes:&[u8]| for b in bytes { h^=*b as u64; h=h.wrapping_mul(0x100000001b3); };
    mix(&(name.len() as u64).to_le_bytes()); mix(name.as_bytes());
    mix(&(transform.len() as u64).to_le_bytes()); mix(transform.as_bytes());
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
pub struct ReplayGuard{seen:HashSet<String>,capacity:usize}
impl ReplayGuard{
    /// Same bound as the Python router's _MAX_REPLAY_IDS. When full,
    /// admission fails closed instead of evicting ids (which would
    /// re-admit replays) or growing without bound.
    pub const MAX_IDS: usize = 100_000;
    pub fn new()->Self{Self::with_capacity(Self::MAX_IDS)}
    pub fn with_capacity(capacity:usize)->Self{
        // Clamp to MAX_IDS: an unbounded caller capacity would
        // defeat the bound this guard exists for.
        Self{seen:HashSet::new(),capacity:capacity.min(Self::MAX_IDS)}}
    pub fn admit(&mut self,id:&str)->bool{
        if id.is_empty()||id.len()>128{return false;}
        if self.seen.contains(id){return false;}
        if self.seen.len()>=self.capacity{return false;}
        self.seen.insert(id.to_string())
    }
}
impl Default for ReplayGuard { fn default()->Self{Self::new()} }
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
        // "s1" and " s1" are one strategy under one cap (Python strips).
        let id=id.trim();
        if out.contains_key(id) { return (HashMap::new(), false); }
        if *share>max_weight { capped=true; }
        out.insert(id.to_string(), share.min(max_weight)*total);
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
    // Cap the caller-supplied limit (Python default 250ms): an
    // unbounded max_ms would judge any offset healthy.
    let healthy=offset_ms.is_finite() && max_ms.is_finite() && max_ms>0.0
        && max_ms<=60_000.0 && offset_ms.abs()<=max_ms;
    (if healthy{"healthy"}else{"degraded"},!healthy)
}
pub fn quality_score(values:&[f64],fresh:&[bool],z:usize) -> bool {
    // Freshness must cover every value; a single fresh flag previously
    // vouched for arbitrarily many values of unknown freshness.
    // Cap z (cf. ocean_anomaly 1..=10): z=usize::MAX made every
    // outlier check un-fireable and read contaminated data as quality.
    if values.is_empty() || fresh.len()!=values.len() || !(1..=10).contains(&z)
        || values.iter().any(|v| !v.is_finite()){return false;}
    let mean=values.iter().sum::<f64>()/values.len() as f64;
    let var=values.iter().map(|v|(v-mean).powi(2)).sum::<f64>()/values.len() as f64;
    if !mean.is_finite() || !var.is_finite() { return false; }
    let std=var.sqrt().max(1e-9);
    let z_outliers=values.iter().filter(|v|((*v-mean).abs()/std)>z as f64).count();
    // The plain z-score is masked by a single gross outlier (it inflates
    // std; max studentized deviation is (n-1)/sqrt(n), so z=4 can never
    // fire for n<=17). Add a median/MAD modified z-score check.
    let mut sorted=values.to_vec();
    sorted.sort_by(|a,b|a.total_cmp(b));
    let median=|s:&[f64]| if s.len()%2==1 {s[s.len()/2]} else {(s[s.len()/2-1]+s[s.len()/2])/2.0};
    let med=median(&sorted);
    let mut devs:Vec<f64>=values.iter().map(|v|(v-med).abs()).collect();
    devs.sort_by(|a,b|a.total_cmp(b));
    let mad=median(&devs);
    let robust_outliers=if mad==0.0 {
        values.iter().filter(|v|**v!=med).count()
    } else {
        values.iter().filter(|v|0.6745*(*v-med).abs()/mad>z as f64).count()
    };
    let fresh_ratio=fresh.iter().filter(|f|**f).count() as f64/fresh.len() as f64;
    z_outliers==0 && robust_outliers==0 && fresh_ratio>=0.95
}
pub fn secrets_audit(env:&HashMap<String,String>,required:&[&str]) -> Vec<String> {
    // Missing, blank and placeholder values are all reported; values
    // themselves are never returned. An empty required list audited
    // nothing and must never read as clear.
    if required.is_empty() { return vec!["<no_required_secrets>".to_string()]; }
    required.iter().filter(|k| match env.get(**k) {
        None => true,
        Some(v) => { let t=v.trim().to_lowercase();
            t.is_empty() || matches!(t.as_str(),
                "secret"|"password"|"changeme"|"change-me"|"placeholder"|"sample"
                |"example"|"todo"|"test"|"none"|"null"|"dummy"|"xxx"
                |"replace_me"|"replace-me"|"your-key"|"not-a-real")
            || t.starts_with("changeme") || t.starts_with("placeholder")
            || t.starts_with("replace") || t.starts_with("your-")
            || t.starts_with("your_") || t.starts_with("example-")
            || t.starts_with("sample-") || t.starts_with("dummy-")
            || t.starts_with("test-secret") || t.starts_with("test-key")
            || t.starts_with("insert-") || t.starts_with("insert_") }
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
    // Unrecognised activity is not evidence of a clean book, and must not
    // dilute the cancel ratio (research_lab/compliance.py).
    if events.iter().any(|(_,t)| !matches!(*t,"order"|"submit"|"cancel"|"fill"|"amend"|"reject")) {
        flags.push("unknown_event_type");
    }
    let cancels=events.iter().filter(|(_,t)|*t=="cancel").count();
    if cancels as f64/events.len() as f64 > cancel_thr { flags.push("high_cancel_ratio"); }
    let mut ts:Vec<i64>=events.iter().map(|(t,_)|*t).collect(); ts.sort();
    // Burst = 5 events inside one window, not any adjacent pair. i128
    // arithmetic: i64 subtraction overflowed (panic in debug, wrap in
    // release) on extreme untrusted timestamps.
    if ts.windows(5).any(|w|(w[4] as i128-w[0] as i128)<=burst as i128){ flags.push("burst"); }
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
    #[test] fn psi_invalid_is_infinite_drift_not_stable(){
        // NaN/inf contamination, empty samples and absurd bin counts must
        // never read as 0.0/"stable".
        assert_eq!(drift_verdict(psi(&[1.0,f64::NAN,3.0],&[1.0,f64::NAN,3.0],10)),"significant");
        assert_eq!(drift_verdict(psi(&[1.0,2.0,f64::INFINITY],&[100.0,200.0,300.0],10)),"significant");
        assert!(psi(&[],&[1.0],10).is_infinite());
        assert!(psi(&[1.0,2.0],&[1.0,2.0],usize::MAX).is_infinite());
        // Unequal sample sizes are valid (normalised histograms).
        assert!(psi(&[1.0,2.0,3.0],&[1.0,2.0,3.0,1.0,2.0,3.0],10)<0.01);
        assert_eq!(drift_verdict(f64::NAN),"significant");}
    #[test] fn tca_invalid_inputs_fail_closed(){
        assert!(tca_impact(f64::NAN,100.0,0.02,0.5).is_none());
        assert!(tca_impact(10.0,f64::NAN,0.02,0.5).is_none());
        assert!(tca_impact(10.0,100.0,-0.02,0.5).is_none());
        assert!(tca_impact(-10.0,100.0,0.02,0.5).is_none());
        assert!(tca_impact(10.0,100.0,0.02,-0.5).is_none());}
    #[test] fn signals_cannot_be_inverted_or_amplified(){
        assert_eq!(resolve_signals(&[(1,-0.8)]),(0.0,"abstain"));
        assert_eq!(resolve_signals(&[(100,0.8)]),(0.0,"abstain"));
        assert_eq!(resolve_signals(&[(1,f64::NAN)]),(0.0,"abstain"));
        assert_eq!(resolve_signals(&[(1,0.2)]),(1.0,"buy"));}
    #[test] fn quality_outlier_masking_and_freshness_coverage(){
        let mut v=[1.0;10]; v[9]=1000.0;
        assert!(!quality_score(&v,&[true;10],4));
        assert!(!quality_score(&[1.0;100],&[true],4));
        assert!(quality_score(&[1.0,2.0,3.0,4.0,5.0,6.0,7.0,8.0,9.0,10.0],&[true;10],4));}
    #[test] fn amihud_and_stress_invalid_are_worst_case(){
        assert!(super::amihud(&[f64::NAN],&[100.0]).is_infinite());
        assert!(super::amihud(&[0.5],&[f64::INFINITY]).is_infinite());
        assert!(super::amihud(&[],&[]).is_infinite());
        assert_eq!(stress_scenarios(&mf(&[("BTC",f64::NAN)]),&mf(&[("BTC",-0.5)])),f64::NEG_INFINITY);
        assert_eq!(stress_scenarios(&mf(&[("BTC",100.0)]),&mf(&[("BTC",-1.5)])),f64::NEG_INFINITY);
        assert_eq!(stress_scenarios(&mf(&[]),&mf(&[("BTC",-0.5)])),f64::NEG_INFINITY);}
    #[test] fn lineage_field_boundary_is_unambiguous(){
        assert_ne!(lineage_hash("ab","c"),lineage_hash("a","bc"));}
    #[test] fn replay_guard_is_bounded_and_fail_closed(){
        let mut g=ReplayGuard::with_capacity(2);
        assert!(g.admit("a")&&g.admit("b"));
        assert!(!g.admit("c")); // full: reject, never evict
        assert!(!g.admit("a"));}
    #[test] fn replay_guard_capacity_cannot_defeat_named_bound(){
        // with_capacity(usize::MAX) previously made the guard
        // unbounded, defeating MAX_IDS (the Python _MAX_REPLAY_IDS).
        let mut g=ReplayGuard::with_capacity(usize::MAX);
        for i in 0..ReplayGuard::MAX_IDS { assert!(g.admit(&format!("id-{i}"))); }
        assert!(!g.admit("one-too-many"));}
    #[test] fn budget_whitespace_alias_is_one_strategy(){
        assert!(risk_budget(&[("a".into(),0.3),(" a".into(),0.3)],1000.0,0.4).0.is_empty());}
    #[test] fn secrets_empty_required_and_placeholders(){
        assert_eq!(secrets_audit(&ms(&[]),&[]),vec!["<no_required_secrets>".to_string()]);
        assert_eq!(secrets_audit(&ms(&[("A","your_api_key_here")]),&["A"]),vec!["A".to_string()]);
        assert_eq!(secrets_audit(&ms(&[("A","xxx")]),&["A"]),vec!["A".to_string()]);}
    #[test] fn compliance_unknown_types_and_extreme_timestamps(){
        let diluted:[(i64,&str);4]=[(0,"cancel"),(100,"bogus"),(200,"bogus"),(300,"bogus")];
        assert!(compliance_review(&diluted,0.5,1).contains(&"unknown_event_type"));
        // Must not panic (debug) or wrap (release) on extreme timestamps.
        let extreme:[(i64,&str);5]=[(i64::MIN,"submit"),(0,"submit"),(1,"submit"),(2,"submit"),(i64::MAX,"submit")];
        assert!(!compliance_review(&extreme,0.5,10).contains(&"burst"));}
    #[test] fn brinson_benchmark_only_segment_and_validation(){
        // Benchmark-only segment B contributes allocation; identity holds.
        let (a,s,i)=super::brinson(&bm(&[("A",1.0)]),&bm(&[("A",0.5),("B",0.5)]),
            &bm(&[("A",0.10)]),&bm(&[("A",0.08),("B",0.05)]));
        assert!(((a+s+i)-(0.10-0.065)).abs()<1e-9);
        // Missing return for a weighted segment / weights not summing to 1.
        assert!(super::brinson(&bm(&[("A",1.0)]),&bm(&[("A",1.0)]),&bm(&[]),&bm(&[("A",0.08)])).0.is_nan());
        assert!(super::brinson(&bm(&[("A",0.5)]),&bm(&[("A",1.0)]),&bm(&[("A",0.1)]),&bm(&[("A",0.08)])).0.is_nan());}
    #[test] fn brinson_overflow_is_nan_sentinel_not_inf(){
        // Finite inputs whose return spread overflows: components must
        // be the NaN fail-closed sentinel, never inf (an inf component
        // can pass a `> threshold` identity/breach comparison).
        let (a,s,i)=super::brinson(&bm(&[("A",0.5),("B",0.5)]),&bm(&[("A",0.5),("B",0.5)]),
            &bm(&[("A",1e308),("B",0.0)]),&bm(&[("A",-1e308),("B",0.0)]));
        assert!(a.is_nan()&&s.is_nan()&&i.is_nan(), "got ({a},{s},{i})");}
    #[test] fn budget_extreme_total_stays_finite(){
        // Allocation is min(share,max_weight)*total with share<=1, so
        // even total=1e308 cannot overflow to inf.
        let (alloc,capped)=risk_budget(&[("a".into(),1.0)],1e308,1.0);
        assert!(!capped&&alloc["a"].is_finite()&&alloc["a"]==1e308);}
    #[test] fn es_overflow_fails_closed(){
        assert!(historical_es(&[-1e308,-1e308,-1e308],0.5).is_none());}
    #[test] fn unbounded_thresholds_cannot_suppress_checks(){
        // z=usize::MAX previously made outlier checks un-fireable.
        let mut v=[1.0;10]; v[9]=1000.0;
        assert!(!quality_score(&v,&[true;10],usize::MAX));
        assert!(!quality_score(&[1.0;10],&[true;10],11));
        assert!(quality_score(&[1.0;10],&[true;10],10));
        // An unbounded clock limit judged any offset healthy.
        assert_eq!(clock_evaluate(1e9,1e12),("degraded",true));
        assert_eq!(clock_evaluate(10.0,60_000.0),("healthy",false));
        assert_eq!(clock_evaluate(10.0,60_001.0),("degraded",true));}
    #[test] fn extreme_finite_inputs_never_panic(){
        assert_eq!(historical_var(&[-1e308,1e308],0.95),Some(1e308));
        assert!(historical_var(&[f64::NAN],0.95).is_none());
        assert!(historical_es(&[f64::NAN],0.95).is_none());
        assert!(!quality_score(&[1e308;10],&[true;10],4));
        assert!(!quality_score(&[-1e308,1e308,-1e308,1e308],&[true;4],4));}
}
