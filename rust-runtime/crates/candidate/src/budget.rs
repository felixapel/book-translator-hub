//! Request-scoped upstream work limits (reference `work_budget.py`).
use std::{
    fmt,
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, Instant},
};

/// Reasons match the reference strings exactly; they are public wire values.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BudgetExceeded(pub &'static str);
impl fmt::Display for BudgetExceeded {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "Work budget exhausted: {}", self.0)
    }
}
impl std::error::Error for BudgetExceeded {}

#[derive(Clone, Copy, Debug)]
pub struct BudgetLimits {
    pub max_attempts: u64,
    pub max_input_bytes: u64,
    pub max_output_tokens: u64,
    pub deadline: Duration,
}

struct State {
    attempts: u64,
    input_bytes: u64,
    output_tokens: u64,
    cancel: Option<&'static str>,
}

struct Inner {
    limits: BudgetLimits,
    deadline: Instant,
    state: Mutex<State>,
}

/// Shared by every provider call of one API request.
#[derive(Clone)]
pub struct WorkBudget(Arc<Inner>);

impl WorkBudget {
    pub fn new(limits: BudgetLimits) -> Self {
        Self::starting_at(limits, Instant::now())
    }
    pub fn starting_at(limits: BudgetLimits, start: Instant) -> Self {
        Self(Arc::new(Inner {
            limits,
            deadline: start + limits.deadline,
            state: Mutex::new(State {
                attempts: 0,
                input_bytes: 0,
                output_tokens: 0,
                cancel: None,
            }),
        }))
    }
    fn lock(&self) -> MutexGuard<'_, State> {
        self.0.state.lock().unwrap_or_else(|p| p.into_inner())
    }
    /// Prevent new provider work; an in-flight call may finish.
    pub fn cancel(&self, reason: &'static str) {
        let mut state = self.lock();
        if state.cancel.is_none() {
            state.cancel = Some(reason);
        }
    }
    pub fn ensure_active(&self) -> Result<(), BudgetExceeded> {
        let state = self.lock();
        if let Some(reason) = state.cancel {
            return Err(BudgetExceeded(reason));
        }
        if Instant::now() >= self.0.deadline {
            return Err(BudgetExceeded("deadline"));
        }
        Ok(())
    }
    pub fn remaining(&self) -> Duration {
        self.0.deadline.saturating_duration_since(Instant::now())
    }
    pub fn deadline(&self) -> Instant {
        self.0.deadline
    }
    /// Reserve one provider call or fail without consuming any counter.
    pub fn reserve_attempt(&self, input: &str, output_tokens: u64) -> Result<(), BudgetExceeded> {
        let input_bytes = input.len() as u64;
        let mut state = self.lock();
        if let Some(reason) = state.cancel {
            return Err(BudgetExceeded(reason));
        }
        if Instant::now() >= self.0.deadline {
            return Err(BudgetExceeded("deadline"));
        }
        let limits = &self.0.limits;
        if state.attempts + 1 > limits.max_attempts {
            return Err(BudgetExceeded("attempts"));
        }
        if state.input_bytes + input_bytes > limits.max_input_bytes {
            return Err(BudgetExceeded("input_bytes"));
        }
        if state.output_tokens + output_tokens > limits.max_output_tokens {
            return Err(BudgetExceeded("output_tokens"));
        }
        state.attempts += 1;
        state.input_bytes += input_bytes;
        state.output_tokens += output_tokens;
        Ok(())
    }
    pub fn snapshot(&self) -> (u64, u64, u64) {
        let state = self.lock();
        (state.attempts, state.input_bytes, state.output_tokens)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn limits(deadline: Duration) -> BudgetLimits {
        BudgetLimits {
            max_attempts: 2,
            max_input_bytes: 10,
            max_output_tokens: 7,
            deadline,
        }
    }

    #[test]
    fn reservations_are_atomic_and_ordered_like_the_reference() {
        let budget = WorkBudget::new(limits(Duration::from_secs(60)));
        budget.reserve_attempt("12345", 3).unwrap();
        // Rejections consume nothing; attempts are checked before bytes/tokens.
        assert_eq!(
            budget.reserve_attempt("123456", 1),
            Err(BudgetExceeded("input_bytes"))
        );
        assert_eq!(
            budget.reserve_attempt("1", 5),
            Err(BudgetExceeded("output_tokens"))
        );
        // UTF-8 bytes, not characters.
        assert_eq!(
            budget.reserve_attempt("ééé", 1),
            Err(BudgetExceeded("input_bytes"))
        );
        budget.reserve_attempt("é", 4).unwrap();
        assert_eq!(budget.snapshot(), (2, 7, 7));
        assert_eq!(
            budget.reserve_attempt("", 1),
            Err(BudgetExceeded("attempts"))
        );
    }

    #[test]
    fn first_cancel_reason_wins_and_deadline_is_absolute() {
        let budget = WorkBudget::new(limits(Duration::from_secs(60)));
        budget.cancel("queue");
        budget.cancel("cancelled");
        assert_eq!(budget.ensure_active(), Err(BudgetExceeded("queue")));
        assert_eq!(budget.reserve_attempt("", 1), Err(BudgetExceeded("queue")));
        let expired = WorkBudget::starting_at(
            limits(Duration::from_millis(1)),
            Instant::now() - Duration::from_secs(1),
        );
        assert_eq!(expired.ensure_active(), Err(BudgetExceeded("deadline")));
        assert_eq!(expired.remaining(), Duration::ZERO);
    }

    #[test]
    fn expired_and_cancelled_budgets_reserve_nothing() {
        // Reference WorkBudget.reserve_attempt raises before touching counters.
        let expired = WorkBudget::starting_at(
            limits(Duration::from_millis(1)),
            Instant::now() - Duration::from_secs(1),
        );
        assert_eq!(
            expired.reserve_attempt("abc", 1),
            Err(BudgetExceeded("deadline"))
        );
        assert_eq!(expired.snapshot(), (0, 0, 0));
        let cancelled = WorkBudget::new(limits(Duration::from_secs(60)));
        cancelled.cancel("cancelled");
        assert_eq!(
            cancelled.reserve_attempt("abc", 1),
            Err(BudgetExceeded("cancelled"))
        );
        assert_eq!(cancelled.snapshot(), (0, 0, 0));
    }
}
