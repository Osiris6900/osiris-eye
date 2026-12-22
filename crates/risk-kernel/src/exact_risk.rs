//! Exact-decimal risk veto: the Rust authority for the checks that
//! were previously decided by Python `Decimal`/`Fraction` arithmetic
//! alone (`_decimal_risk_reason`, `_fresh`, fill-time cash/position
//! sufficiency, reference-price deviation in `paper_execution.py`).
//!
//! No floats anywhere: values are scaled integers
//! (`mantissa * 10^-scale`) over a small sign-magnitude bignum
//! (base 1e9 limbs), so ledger amounts with thousands of digits
//! (e.g. `1000 - 1e-300`) compare and multiply exactly. No new
//! dependency is taken for this; the arithmetic surface is only
//! parse / compare / add / multiply, each unit-tested below and
//! pinned to the Python mirror by the shared conformance vectors in
//! `tests/exact_risk_conformance.csv`.
//!
//! Paper-only: an approval here is `approved_for_simulation_only`,
//! never a live order. Every malformed or out-of-bound input is a
//! rejection, never a panic.

/// Bounds on untrusted decimal text. The Python ledger accepts at
/// most 4096 coefficient digits / exponent magnitude 2000 for
/// aggregate balances; anything beyond that is invalid input here.
pub const MAX_DECIMAL_DIGITS: usize = 4096;
pub const MAX_DECIMAL_SCALE: i64 = 4096;
const LIMB_BASE: u64 = 1_000_000_000;

/// Sign-magnitude bignum, little-endian base-1e9 limbs, trimmed so
/// the top limb is non-zero; zero is `sign == 0` with no limbs.
#[derive(Debug, Clone, PartialEq, Eq)]
struct BigInt {
    sign: i8,
    limbs: Vec<u32>,
}

impl BigInt {
    fn zero() -> Self {
        Self { sign: 0, limbs: Vec::new() }
    }

    fn from_digits(digits: &[u8], negative: bool) -> Self {
        // digits: ASCII decimal digits, most significant first.
        let mut limbs = Vec::new();
        let mut end = digits.len();
        while end > 0 {
            let start = end.saturating_sub(9);
            let mut limb: u32 = 0;
            for &d in &digits[start..end] {
                limb = limb * 10 + u32::from(d - b'0');
            }
            limbs.push(limb);
            end = start;
        }
        let mut value = Self { sign: if negative { -1 } else { 1 }, limbs };
        value.trim();
        value
    }

    fn trim(&mut self) {
        while self.limbs.last() == Some(&0) {
            self.limbs.pop();
        }
        if self.limbs.is_empty() {
            self.sign = 0;
        }
    }

    fn is_zero(&self) -> bool {
        self.sign == 0
    }

    /// Number of decimal digits in the magnitude (0 for zero).
    fn decimal_digits(&self) -> i64 {
        if self.limbs.is_empty() {
            return 0;
        }
        let top = self.limbs[self.limbs.len() - 1];
        let mut top_digits = 0i64;
        let mut rest = top;
        while rest > 0 {
            top_digits += 1;
            rest /= 10;
        }
        (self.limbs.len() as i64 - 1) * 9 + top_digits
    }

    fn cmp_magnitude(&self, other: &Self) -> std::cmp::Ordering {
        use std::cmp::Ordering;
        if self.limbs.len() != other.limbs.len() {
            return self.limbs.len().cmp(&other.limbs.len());
        }
        for i in (0..self.limbs.len()).rev() {
            if self.limbs[i] != other.limbs[i] {
                return self.limbs[i].cmp(&other.limbs[i]);
            }
        }
        Ordering::Equal
    }

    fn add_magnitude(&self, other: &Self) -> Vec<u32> {
        let mut out = Vec::with_capacity(self.limbs.len().max(other.limbs.len()) + 1);
        let mut carry: u64 = 0;
        for i in 0..self.limbs.len().max(other.limbs.len()) {
            let a = u64::from(self.limbs.get(i).copied().unwrap_or(0));
            let b = u64::from(other.limbs.get(i).copied().unwrap_or(0));
            let sum = a + b + carry;
            out.push((sum % LIMB_BASE) as u32);
            carry = sum / LIMB_BASE;
        }
        if carry > 0 {
            out.push(carry as u32);
        }
        out
    }

    /// Magnitude subtraction; caller guarantees |self| >= |other|.
    fn sub_magnitude(&self, other: &Self) -> Vec<u32> {
        let mut out = Vec::with_capacity(self.limbs.len());
        let mut borrow: i64 = 0;
        for i in 0..self.limbs.len() {
            let a = i64::from(self.limbs[i]);
            let b = i64::from(other.limbs.get(i).copied().unwrap_or(0));
            let mut diff = a - b - borrow;
            if diff < 0 {
                diff += LIMB_BASE as i64;
                borrow = 1;
            } else {
                borrow = 0;
            }
            out.push(diff as u32);
        }
        out
    }

    fn add(&self, other: &Self) -> Self {
        if self.is_zero() {
            return other.clone();
        }
        if other.is_zero() {
            return self.clone();
        }
        if self.sign == other.sign {
            let mut value = Self { sign: self.sign, limbs: self.add_magnitude(other) };
            value.trim();
            return value;
        }
        match self.cmp_magnitude(other) {
            std::cmp::Ordering::Equal => Self::zero(),
            std::cmp::Ordering::Greater => {
                let mut value = Self { sign: self.sign, limbs: self.sub_magnitude(other) };
                value.trim();
                value
            }
            std::cmp::Ordering::Less => {
                let mut value = Self { sign: other.sign, limbs: other.sub_magnitude(self) };
                value.trim();
                value
            }
        }
    }

    fn neg(&self) -> Self {
        Self { sign: -self.sign, limbs: self.limbs.clone() }
    }

    fn mul(&self, other: &Self) -> Self {
        if self.is_zero() || other.is_zero() {
            return Self::zero();
        }
        let mut limbs = vec![0u32; self.limbs.len() + other.limbs.len()];
        for (i, &a) in self.limbs.iter().enumerate() {
            let mut carry: u64 = 0;
            for (j, &b) in other.limbs.iter().enumerate() {
                let idx = i + j;
                let cur = u64::from(limbs[idx]) + u64::from(a) * u64::from(b) + carry;
                limbs[idx] = (cur % LIMB_BASE) as u32;
                carry = cur / LIMB_BASE;
            }
            let mut idx = i + other.limbs.len();
            while carry > 0 {
                let cur = u64::from(limbs[idx]) + carry;
                limbs[idx] = (cur % LIMB_BASE) as u32;
                carry = cur / LIMB_BASE;
                idx += 1;
            }
        }
        let mut value = Self { sign: self.sign * other.sign, limbs };
        value.trim();
        value
    }

    fn mul_pow10(&self, mut exponent: i64) -> Self {
        if self.is_zero() || exponent == 0 {
            return self.clone();
        }
        // Whole-limb shift first, then a small multiplier.
        let limb_shift = (exponent / 9) as usize;
        exponent %= 9;
        let mut limbs = vec![0u32; limb_shift];
        limbs.extend_from_slice(&self.limbs);
        let mut value = Self { sign: self.sign, limbs };
        if exponent > 0 {
            let factor = 10u64.pow(exponent as u32);
            let mut carry: u64 = 0;
            for limb in &mut value.limbs {
                let cur = u64::from(*limb) * factor + carry;
                *limb = (cur % LIMB_BASE) as u32;
                carry = cur / LIMB_BASE;
            }
            while carry > 0 {
                value.limbs.push((carry % LIMB_BASE) as u32);
                carry /= LIMB_BASE;
            }
        }
        value.trim();
        value
    }
}

/// Exact decimal: `mantissa * 10^-scale`. Scale may be negative
/// (trailing zeros in the integer part).
#[derive(Debug, Clone)]
pub struct ExactDecimal {
    mantissa: BigInt,
    scale: i64,
}

impl ExactDecimal {
    pub fn zero() -> Self {
        Self { mantissa: BigInt::zero(), scale: 0 }
    }

    /// Strict parse: `-?digits(.digits)?([eE][+-]?digits)?` and
    /// nothing else. No whitespace, no `+` sign on the mantissa, no
    /// bare `.5`/`5.`, no NaN/Infinity spellings.
    pub fn parse(text: &str) -> Option<Self> {
        let bytes = text.as_bytes();
        if bytes.is_empty() || bytes.len() > MAX_DECIMAL_DIGITS + 32 {
            return None;
        }
        let mut i = 0;
        let negative = if bytes[0] == b'-' {
            i = 1;
            true
        } else {
            false
        };
        let int_start = i;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
        if i == int_start {
            return None;
        }
        let mut digits: Vec<u8> = bytes[int_start..i].to_vec();
        let mut scale: i64 = 0;
        if i < bytes.len() && bytes[i] == b'.' {
            i += 1;
            let frac_start = i;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            if i == frac_start {
                return None;
            }
            scale = (i - frac_start) as i64;
            digits.extend_from_slice(&bytes[frac_start..i]);
        }
        if i < bytes.len() && (bytes[i] == b'e' || bytes[i] == b'E') {
            i += 1;
            let mut exp_negative = false;
            if i < bytes.len() && (bytes[i] == b'+' || bytes[i] == b'-') {
                exp_negative = bytes[i] == b'-';
                i += 1;
            }
            let exp_start = i;
            let mut exponent: i64 = 0;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                exponent = exponent.checked_mul(10)?.checked_add(i64::from(bytes[i] - b'0'))?;
                if exponent > MAX_DECIMAL_SCALE {
                    return None;
                }
                i += 1;
            }
            if i == exp_start {
                return None;
            }
            scale = if exp_negative {
                scale.checked_add(exponent)?
            } else {
                scale.checked_sub(exponent)?
            };
        }
        if i != bytes.len() {
            return None;
        }
        // Leading zeros do not count against the digit bound; the
        // significant coefficient does.
        let significant = digits.iter().skip_while(|&&d| d == b'0').count();
        if significant > MAX_DECIMAL_DIGITS || scale.abs() > MAX_DECIMAL_SCALE {
            return None;
        }
        Some(Self { mantissa: BigInt::from_digits(&digits, negative), scale })
    }

    pub fn sign(&self) -> i8 {
        self.mantissa.sign
    }

    pub fn is_zero(&self) -> bool {
        self.mantissa.is_zero()
    }

    fn aligned_mantissas(&self, other: &Self) -> (BigInt, BigInt) {
        // Bring both to the larger scale by scaling the other up.
        // The scale gap is bounded by the parse bounds plus one
        // multiplication, so this stays proportional to input size.
        if self.scale == other.scale {
            (self.mantissa.clone(), other.mantissa.clone())
        } else if self.scale > other.scale {
            (
                self.mantissa.clone(),
                other.mantissa.mul_pow10(self.scale - other.scale),
            )
        } else {
            (
                self.mantissa.mul_pow10(other.scale - self.scale),
                other.mantissa.clone(),
            )
        }
    }

    pub fn cmp_exact(&self, other: &Self) -> std::cmp::Ordering {
        use std::cmp::Ordering;
        if self.sign() != other.sign() {
            return self.sign().cmp(&other.sign());
        }
        if self.is_zero() {
            return Ordering::Equal;
        }
        // Adjusted exponent (position of the most significant digit)
        // decides magnitude before any alignment work.
        let self_adj = self.mantissa.decimal_digits() - self.scale;
        let other_adj = other.mantissa.decimal_digits() - other.scale;
        if self_adj != other_adj {
            let magnitude = self_adj.cmp(&other_adj);
            return if self.sign() > 0 { magnitude } else { magnitude.reverse() };
        }
        let (a, b) = self.aligned_mantissas(other);
        a.cmp_magnitude(&b).then(Ordering::Equal).reverse_if(self.sign() < 0)
    }

    pub fn add(&self, other: &Self) -> Self {
        let scale = self.scale.max(other.scale);
        let (a, b) = self.aligned_mantissas(other);
        Self { mantissa: a.add(&b), scale }
    }

    pub fn sub(&self, other: &Self) -> Self {
        let negated = Self { mantissa: other.mantissa.neg(), scale: other.scale };
        self.add(&negated)
    }

    pub fn abs(&self) -> Self {
        Self {
            mantissa: BigInt {
                sign: if self.mantissa.sign == 0 { 0 } else { 1 },
                limbs: self.mantissa.limbs.clone(),
            },
            scale: self.scale,
        }
    }

    pub fn mul(&self, other: &Self) -> Self {
        Self {
            mantissa: self.mantissa.mul(&other.mantissa),
            scale: self.scale + other.scale,
        }
    }

    pub fn mul_small(&self, factor: i64) -> Self {
        let text = factor.to_string();
        match Self::parse(&text) {
            Some(parsed) => self.mul(&parsed),
            None => Self::zero(),
        }
    }

    fn gt(&self, other: &Self) -> bool {
        self.cmp_exact(other) == std::cmp::Ordering::Greater
    }
    fn lt(&self, other: &Self) -> bool {
        self.cmp_exact(other) == std::cmp::Ordering::Less
    }
}

trait ReverseIf {
    fn reverse_if(self, condition: bool) -> Self;
}
impl ReverseIf for std::cmp::Ordering {
    fn reverse_if(self, condition: bool) -> Self {
        if condition { self.reverse() } else { self }
    }
}

/// One exact-veto decision. All amounts are decimal strings exactly
/// as read from the paper ledger; `mark_price` is the independent
/// stored mark (`None` skips only the deviation check -- freshness
/// is still decided from `mark_age_seconds`, which is mandatory).
#[derive(Debug, Clone)]
pub struct ExactRiskInput<'a> {
    pub side: &'a str,
    pub quantity: &'a str,
    pub price: &'a str,
    pub fee: &'a str,
    pub cash: &'a str,
    pub held_quantity: &'a str,
    pub position_notional: &'a str,
    pub gross_exposure: &'a str,
    pub max_order_notional: &'a str,
    pub max_position_notional: &'a str,
    pub max_gross_exposure: &'a str,
    pub mark_price: Option<&'a str>,
    pub mark_age_seconds: Option<&'a str>,
    pub max_mark_age_seconds: &'a str,
    pub max_future_skew_seconds: &'a str,
    pub max_deviation_bps: i64,
}

pub const EXACT_APPROVED: &str = "approved_for_simulation_only";

/// Decide the exact veto. Ordering is part of the contract and is
/// mirrored in Python (`osiris_api.rust_exact_risk.exact_decision`):
/// invalid input, stale mark, reference deviation, order cap, then
/// side-specific position/gross/cash (buy) or held/fee/position
/// (sell) sufficiency. Returns the reason string verbatim.
pub fn exact_risk_decision(input: &ExactRiskInput) -> &'static str {
    let parse = ExactDecimal::parse;
    let (Some(quantity), Some(price), Some(fee), Some(cash), Some(held), Some(position),
         Some(gross), Some(max_order), Some(max_position), Some(max_gross),
         Some(max_age), Some(max_skew)) = (
        parse(input.quantity), parse(input.price), parse(input.fee), parse(input.cash),
        parse(input.held_quantity), parse(input.position_notional),
        parse(input.gross_exposure), parse(input.max_order_notional),
        parse(input.max_position_notional), parse(input.max_gross_exposure),
        parse(input.max_mark_age_seconds), parse(input.max_future_skew_seconds),
    ) else {
        return "exact_risk_invalid_input";
    };
    let mark = match input.mark_price {
        None => None,
        Some(text) => match parse(text) {
            Some(value) => Some(value),
            None => return "exact_risk_invalid_input",
        },
    };
    let side_buy = match input.side {
        "BUY" => true,
        "SELL" => false,
        _ => return "exact_risk_invalid_input",
    };
    if quantity.sign() <= 0
        || price.sign() <= 0
        || fee.sign() < 0
        || held.sign() < 0
        || position.sign() < 0
        || gross.sign() < 0
        || max_order.sign() <= 0
        || max_position.sign() <= 0
        || max_gross.sign() <= 0
        || max_age.sign() <= 0
        || max_skew.sign() < 0
        || !(1..=1_000_000).contains(&input.max_deviation_bps)
        || mark.as_ref().is_some_and(|m| m.sign() <= 0)
    {
        return "exact_risk_invalid_input";
    }
    // Mark freshness: a missing age can never approve. Age is exact
    // seconds (may be fractional/negative for future skew).
    let Some(age) = input.mark_age_seconds.and_then(parse) else {
        return "stale_market_data";
    };
    if age.gt(&max_age) || age.lt(&max_skew.mul_small(-1)) {
        return "stale_market_data";
    }
    // Reference-price deviation against the independent stored mark:
    // |price - mark| * 10000 > bps * mark, all exact.
    if let Some(mark) = &mark {
        let deviation = price.sub(mark).abs().mul_small(10_000);
        let bound = mark.mul_small(input.max_deviation_bps);
        if deviation.gt(&bound) {
            return "reference_price_deviation_exceeded";
        }
    }
    let notional = quantity.mul(&price);
    if notional.gt(&max_order) {
        return "max_order_notional_exceeded";
    }
    if side_buy {
        if position.add(&notional).gt(&max_position) {
            return "max_position_notional_exceeded";
        }
        if gross.add(&notional).gt(&max_gross) {
            return "exposure_budget_exceeded";
        }
        // Fill-time cash sufficiency, fee included. Cash itself may
        // be negative in a broken ledger; that simply fails here.
        if notional.add(&fee).gt(&cash) {
            return "insufficient_paper_cash";
        }
    } else {
        if quantity.gt(&held) {
            return "insufficient_paper_position";
        }
        if fee.gt(&notional) {
            return "fee_exceeds_sell_proceeds";
        }
        if notional.gt(&position) || notional.gt(&gross) {
            return "invalid_order_or_position";
        }
    }
    EXACT_APPROVED
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dec(text: &str) -> ExactDecimal {
        ExactDecimal::parse(text).expect("parse")
    }

    #[test]
    fn parse_rejects_non_decimal_spellings() {
        for bad in ["", "-", "+1", ".5", "5.", "1e", "1e+", "NaN", "inf", " 1", "1 ",
                    "1_000", "0x10", "--1", "1.2.3", "1e99999"] {
            assert!(ExactDecimal::parse(bad).is_none(), "{bad}");
        }
        for good in ["0", "-0", "1", "-1.25", "1e3", "1E-3", "0.0001", "1000"] {
            assert!(ExactDecimal::parse(good).is_some(), "{good}");
        }
    }

    #[test]
    fn exact_compare_beyond_float() {
        // Indistinguishable in f64, distinct exactly.
        assert!(dec("10000000000000000.01").gt(&dec("10000000000000000")));
        assert!(dec("0.1").add(&dec("0.2")).cmp_exact(&dec("0.3")) == std::cmp::Ordering::Equal);
        assert!(dec("-5").lt(&dec("-4.999")));
        assert!(dec("1e-300").gt(&dec("0")));
        assert!(dec("1000").sub(&dec("1e-300")).lt(&dec("1000")));
    }

    #[test]
    fn exact_multiply_large() {
        let product = dec("123456789123456789").mul(&dec("987654321987654321"));
        assert_eq!(
            product.cmp_exact(&dec("121932631356500531347203169112635269")),
            std::cmp::Ordering::Equal
        );
        let scaled = dec("1.005").mul(&dec("100"));
        assert_eq!(scaled.cmp_exact(&dec("100.5")), std::cmp::Ordering::Equal);
    }

    #[test]
    fn shared_conformance_vectors() {
        let vectors = include_str!("../../../tests/exact_risk_conformance.csv");
        let mut cases = 0;
        for line in vectors.lines().filter(|l| !l.is_empty() && !l.starts_with('#')) {
            let f: Vec<&str> = line.split('|').collect();
            assert_eq!(f.len(), 17, "bad vector: {line}");
            let input = ExactRiskInput {
                side: f[0], quantity: f[1], price: f[2], fee: f[3], cash: f[4],
                held_quantity: f[5], position_notional: f[6], gross_exposure: f[7],
                max_order_notional: f[8], max_position_notional: f[9],
                max_gross_exposure: f[10],
                mark_price: if f[11] == "absent" { None } else { Some(f[11]) },
                mark_age_seconds: if f[12] == "absent" { None } else { Some(f[12]) },
                max_mark_age_seconds: f[13], max_future_skew_seconds: f[14],
                max_deviation_bps: f[15].parse().expect("bps"),
            };
            assert_eq!(exact_risk_decision(&input), f[16], "vector: {line}");
            cases += 1;
        }
        assert!(cases >= 30, "conformance fixture incomplete: {cases}");
    }
}
