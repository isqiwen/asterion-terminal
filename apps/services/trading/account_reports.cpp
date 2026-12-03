#include "account_wire.hpp"
#include "live_account_state.hpp"
#include <asterion/base/error.hpp>
#include <asterion/base/id.hpp>
#include <asterion/futures/trading_days.hpp>
#include <asterion/protocol/trading.hpp>
#include <asterion/system/durable_file.hpp>
#include <asterion/system/log.hpp>
#include <algorithm>
#include <chrono>
#include <fstream>
#include <map>
#include <set>

namespace asterion::trading {

using namespace account_wire;

void LiveAccountState::record_submission(
    const AccountRequest& request,
    const SubmitOrder& submit,
    const std::string& broker_key,
    const std::string& trading_day)
{
    const auto& order = submit.order;
    order_origins_[order.id] = {
        dashed(trading_day),
        order.instrument,
        submit.strategy ? submit.strategy->instance : "",
        request.id,
        broker_key,
        order.side,
        submit.offset,
        submit.strategy ? submit.strategy->target_sequence : 0,
        submit.strategy ? submit.strategy->leg : 0,
        order.quantity
    };
    if (submit.strategy)
        instance_orders_[submit.strategy->instance].push_back(order.id);
    intents_[order.id] = {
        broker_key,
        trading_day,
        order.instrument,
        order.side,
        submit.offset,
        order.quantity,
        order.limit_price,
        std::nullopt,
        submit.strategy
    };
}

void LiveAccountState::record_not_sent(const OrderNotSent& result)
{
    if (!intents_.erase(result.order_id))
        throw std::invalid_argument("invalid unsent live order result");
    auto& origin = order_origins_.at(result.order_id);
    origin.evidence = ::trading::RECEIPT_EVIDENCE_NOT_SENT;
    origin.order_error = result.error_code;
}

bool LiveAccountState::uncounted_cancel(const BrokerOrder& order) const
{
    if (order.status != BrokerOrderStatus::cancelled || cancel_awaited_.contains(order.order_id))
        return false;
    const auto origin = order_origins_.find(order.order_id);
    return origin == order_origins_.end()
        || origin->second.evidence != ::trading::RECEIPT_EVIDENCE_BROKER;
}

std::uint32_t LiveAccountState::contract_cancels(
    const BrokerSnapshot& state,
    const InstrumentId& instrument) const
{
    std::uint32_t count = 0;
    if (const auto day = cancels_.find(dashed(state.trading_day)); day != cancels_.end())
        if (const auto row = day->second.find(instrument); row != day->second.end())
            count = row->second.cancels;
    for (const auto& order : state.orders)
        if (order.instrument == instrument && uncounted_cancel(order))
            ++count;
    return count;
}

void LiveAccountState::retire_terminal(const TerminalOrder& order)
{
    auto& origin = order_origins_.at(order.order_id);
    const bool first = origin.evidence != ::trading::RECEIPT_EVIDENCE_BROKER;
    origin.evidence = ::trading::RECEIPT_EVIDENCE_BROKER;
    origin.state = wire_state(order.status);
    origin.filled = order.filled;
    origin.order_error = order.status == BrokerOrderStatus::rejected ? order.error_code : 0;
    if (!first)
        return;
    const bool requested = cancel_awaited_.erase(order.order_id) != 0;
    if (order.status == BrokerOrderStatus::cancelled) {
        if (!requested)
            ++cancels_[origin.day][origin.instrument].cancels;
    } else if (requested) {
        ++cancels_[origin.day][origin.instrument].rejected_cancels;
    }
    ++close_state_revision_;
    intents_.erase(order.order_id);
}

void LiveAccountState::attach_cancels(::trading::DayClose& close, const BrokerSnapshot* state) const
{
    std::map<InstrumentId, CancelCount> counts;
    if (const auto recorded = cancels_.find(close.trading_day()); recorded != cancels_.end())
        counts = recorded->second;
    if (state && dashed(state->trading_day) == close.trading_day()) {
        for (const auto& order : state->orders) {
            if (uncounted_cancel(order))
                ++counts[order.instrument].cancels;
            else if (!order.order_id.empty() && cancel_awaited_.contains(order.order_id)
                && working(order.status) && order.cancel_error)
                ++counts[order.instrument].rejected_cancels;
        }
    }
    for (const auto& item : close.cancels()) {
        auto& row = counts[{item.instrument().exchange(), item.instrument().symbol()}];
        row.cancels = std::max(row.cancels, item.cancels());
        row.rejected_cancels = std::max(row.rejected_cancels, item.rejected_cancels());
    }
    close.clear_cancels();
    for (const auto& [instrument, item] : counts) {
        if (!item.cancels && !item.rejected_cancels)
            continue;
        auto* out = close.add_cancels();
        put(out->mutable_instrument(), instrument);
        out->set_cancels(item.cancels);
        out->set_rejected_cancels(item.rejected_cancels);
    }
}

void LiveAccountState::record_mark(const InstrumentId& instrument, MarketMark mark)
{
    const auto found = market_marks_.find(instrument);
    if (found != market_marks_.end()
        && (found->second.source_ms > mark.source_ms
            || (found->second.source_ms == mark.source_ms && found->second.price == mark.price
                && found->second.day == mark.day)))
        return;
    market_marks_.insert_or_assign(instrument, std::move(mark));
    ++close_state_revision_;
}

void LiveAccountState::observe_quotes(std::span<const MarketQuote> quotes)
{
    const auto wall = utc_now_ms(*clock_);
    const auto now = steady_now(*clock_);
    for (const auto& q : quotes) {
        const auto expiry = quote_expiry_ms(q.source_ms, q.received_ms);
        if (q.last && *q.last > Decimal{} && !q.trading_day.empty() && q.received_ms <= wall
            && wall < expiry)
            record_mark(
                q.instrument,
                {q.trading_day,
                    *q.last,
                    std::min(q.source_ms, q.received_ms),
                    now + std::chrono::milliseconds{expiry - wall}});
    }
    std::optional<::trading::DayClose> to_save;
    trader_->observe([&](const BrokerSnapshot& state) {
        const auto basis =
            std::tuple{state.connection_generation, state.sequence, close_state_revision_};
        const bool basis_changed = last_close_basis_ != basis;
        const auto today = dashed(state.trading_day);
        if (basis_changed) {
            const auto day = latest_.trading_day();
            const bool previous_close_pending =
                !day.empty() && today > day && !closes_.contains(day);
            if (!previous_close_pending && state.funds && state.positions_reconciled
                && !today.empty() && today >= day) {
                latest_ = close_with_valuation(state);
                attach_cancels(latest_, &state);
                to_save = latest_;
            }
            if (!previous_close_pending)
                last_close_basis_ = basis;
        } else if (latest_dirty_
            && steady_now(*clock_) - latest_saved_at_ >= std::chrono::seconds{1}) {
            to_save = latest_;
        }
        if (basis_changed)
            evaluate_risk_alerts(state);
    });
    if (peak_active_)
        save_drawdown_peak(true);
    if (to_save)
        save_latest_close(*to_save);
}

LiveAccountState::Valuation LiveAccountState::valuation(const BrokerSnapshot& state) const
{
    if (!state.funds)
        return {};
    const auto& f = *state.funds;
    Decimal dynamic_equity = f.balance;
    const auto cent = Decimal::parse("0.01");
    const auto now = steady_now(*clock_);
    for (const auto& pos : state.positions) {
        const auto qty = pos.today + pos.yesterday;
        if (qty <= Decimal{} || pos.cost <= Decimal{})
            continue;
        const auto mark = market_marks_.find(pos.instrument);
        const auto* terms = policy_->find(pos.instrument);
        if (mark == market_marks_.end() || mark->second.day != state.trading_day || !terms
            || mark->second.source_ms <= state.valuation_basis_ms || now >= mark->second.expires_at)
            continue;
        const auto notional = quantize(
            multiply(qty * terms->instrument.multiplier, mark->second.price, Rounding::half_up),
            cent,
            Rounding::half_up);
        const auto live_profit = pos.side == Side::buy ? notional - pos.cost : pos.cost - notional;
        dynamic_equity = dynamic_equity + (live_profit - pos.profit);
    }
    const auto day_baseline = f.pre_balance + f.deposit - f.withdraw;
    const auto daily_loss =
        day_baseline > dynamic_equity ? day_baseline - dynamic_equity : Decimal{};
    const auto today = dashed(state.trading_day);
    const auto net_cashflow = f.deposit - f.withdraw;
    const auto pre_cashflow_equity = dynamic_equity - net_cashflow;
    if (!today.empty()) {
        if (peak_.day == today) {
            peak_.before_cashflow = std::max(peak_.before_cashflow, pre_cashflow_equity);
        } else if (peak_.day.empty() || today > peak_.day) {
            Decimal prior_peak{};
            if (!peak_.day.empty()) {
                prior_peak = peak_.effective;
            } else {
                const auto parse_opt = [](const ::common::Decimal& d) {
                    return d.text().empty() ? Decimal{} : Decimal::parse(d.text());
                };
                const ::trading::DayClose* saved = nullptr;
                if (!latest_.trading_day().empty() && latest_.has_funds()
                    && latest_.funds().has_peak_equity()) {
                    saved = &latest_;
                } else if (!closes_.empty() && closes_.rbegin()->second.has_funds()
                    && closes_.rbegin()->second.funds().has_peak_equity()) {
                    saved = &closes_.rbegin()->second;
                }
                if (saved) {
                    if (saved->trading_day() == today) {
                        prior_peak = parse_opt(saved->funds().peak_equity())
                            - (parse_opt(saved->funds().deposit())
                                - parse_opt(saved->funds().withdraw()));
                    } else if (saved->trading_day() < today) {
                        prior_peak = parse_opt(saved->funds().peak_equity());
                    }
                }
            }
            peak_.day = today;
            peak_.before_cashflow = std::max({prior_peak, f.pre_balance, pre_cashflow_equity});
        }
    }
    const auto effective_peak = today.empty() ? std::max(f.pre_balance, dynamic_equity)
                                              : peak_.before_cashflow + net_cashflow;
    if (!today.empty())
        peak_.effective = effective_peak;
    const auto drawdown =
        effective_peak > dynamic_equity ? effective_peak - dynamic_equity : Decimal{};
    return {dynamic_equity, effective_peak, daily_loss, drawdown};
}

::trading::DayClose LiveAccountState::close_with_valuation(const BrokerSnapshot& state) const
{
    auto close = close_of(state);
    if (state.funds) {
        const auto val = valuation(state);
        put(close.mutable_funds()->mutable_dynamic_equity(), val.dynamic_equity);
        put(close.mutable_funds()->mutable_peak_equity(), val.effective_peak);
    }
    return close;
}

std::vector<std::string>
LiveAccountState::active_risk_breaches(const BrokerSnapshot& state, const Valuation& val) const
{
    std::vector<std::string> breaches;
    for (const auto& [key, quantity] : state.non_speculative)
        breaches.push_back(
            "non_speculative:" + key.first.venue + "." + key.first.symbol + ":" + key.second + ":"
            + quantity.str());
    const auto& lim = policy_->definition.limits;
    const auto today = dashed(state.trading_day);
    if (lim.max_drawdown > Decimal{} && (peak_needs_review_ || peak_write_failed_))
        breaches.emplace_back("drawdown_unverified");
    if (state.funds && state.phase == BrokerPhase::ready) {
        if (lim.max_daily_loss > Decimal{} && val.daily_loss >= lim.max_daily_loss)
            breaches.emplace_back("daily_loss");
        if (lim.max_drawdown > Decimal{} && val.drawdown >= lim.max_drawdown)
            breaches.emplace_back("drawdown");
        if (lim.max_margin_ratio > Decimal{}
            && (val.dynamic_equity <= Decimal{}
                || state.funds->margin + state.funds->frozen_margin
                    > multiply(val.dynamic_equity, lim.max_margin_ratio, Rounding::toward_zero)))
            breaches.emplace_back("margin_ratio");
    }
    if (lim.max_daily_cancels_per_contract > 0 && !today.empty()) {
        std::map<InstrumentId, std::uint32_t> day_cancels;
        if (const auto day_it = cancels_.find(today); day_it != cancels_.end())
            for (const auto& [inst, count] : day_it->second)
                day_cancels[inst] += count.cancels;
        for (const auto& order : state.orders)
            if (uncounted_cancel(order))
                ++day_cancels[order.instrument];
        for (const auto& [inst, cancels] : day_cancels)
            if (cancels >= lim.max_daily_cancels_per_contract)
                breaches.push_back("daily_cancels:" + inst.venue + "." + inst.symbol);
    }
    return breaches;
}

void LiveAccountState::evaluate_risk_alerts(const BrokerSnapshot& state) const
{
    if (!alerts_ || state.trading_day.empty())
        return;
    const auto val = valuation(state);
    const auto breaches = active_risk_breaches(state, val);
    const auto has = [&](std::string_view code) {
        return std::ranges::find(breaches, code) != breaches.end();
    };
    if (state.funds && state.phase == BrokerPhase::ready) {
        if (has("drawdown_unverified"))
            alerts_->notify(
                "risk_limit_breached",
                "drawdown_unverified",
                "drawdown peak requires verification");
        else
            alerts_->clear("drawdown_unverified");
        const auto loss_key = "risk_daily_loss:" + state.trading_day + ":" + policy_->revision;
        if (has("daily_loss"))
            alerts_->notify(
                "risk_limit_breached",
                loss_key,
                "daily loss limit breached: " + val.daily_loss.str(),
                {{"reason", "daily_loss"},
                    {"daily_loss", val.daily_loss.str()},
                    {"dynamic_equity", val.dynamic_equity.str()},
                    {"trading_day", state.trading_day}});
        else
            alerts_->clear(loss_key);

        const auto dd_key = "risk_drawdown:" + policy_->revision;
        if (has("drawdown"))
            alerts_->notify(
                "risk_limit_breached",
                dd_key,
                "max drawdown limit breached: " + val.drawdown.str(),
                {{"reason", "drawdown"},
                    {"drawdown", val.drawdown.str()},
                    {"dynamic_equity", val.dynamic_equity.str()},
                    {"peak_equity", val.effective_peak.str()}});
        else
            alerts_->clear(dd_key);

        const auto margin_key = "risk_margin_ratio:" + state.trading_day + ":" + policy_->revision;
        if (has("margin_ratio"))
            alerts_->notify(
                "risk_limit_breached",
                margin_key,
                "margin ratio limit breached",
                {{"reason", "margin_ratio"},
                    {"margin", state.funds->margin.str()},
                    {"frozen_margin", state.funds->frozen_margin.str()},
                    {"dynamic_equity", val.dynamic_equity.str()},
                    {"trading_day", state.trading_day}});
        else
            alerts_->clear(margin_key);
    }

    for (const auto& breach : breaches) {
        if (!breach.starts_with("daily_cancels:"))
            continue;
        const auto inst = breach.substr(std::string_view("daily_cancels:").size());
        alerts_->notify(
            "risk_limit_breached",
            "risk_daily_cancels:" + state.trading_day + ":" + inst + ":" + policy_->revision,
            inst + " daily cancel limit breached",
            {{"reason", "daily_cancels"}, {"contract", inst}, {"trading_day", state.trading_day}});
    }
}

void LiveAccountState::load_drawdown_peak(bool new_account)
{
    const auto path = directory_ / "ctp-flow/drawdown_peak.json";
    try {
        const auto status = std::filesystem::symlink_status(path);
        if (!std::filesystem::exists(status)) {
            peak_needs_review_ =
                !new_account && policy_->definition.limits.max_drawdown > Decimal{};
            return;
        }
        if (!std::filesystem::is_regular_file(status) || std::filesystem::file_size(path) > 1024)
            throw std::invalid_argument("expected a regular peak record");
        std::ifstream input(path);
        const auto record =
            parse_json(std::string(std::istreambuf_iterator<char>(input), {}), 1024);
        require_fields(record, {"day", "before_cashflow", "effective", "active"});
        EquityPeak saved{
            record.at("day").get<std::string>(),
            Decimal::parse(record.at("before_cashflow").get<std::string>()),
            Decimal::parse(record.at("effective").get<std::string>())
        };
        if (!saved.day.empty())
            (void)parse_trading_date(saved.day);
        peak_needs_review_ = record.at("active").get<bool>();
        saved_peak_ = saved;
        const auto& funds = latest_.funds();
        if (latest_.has_funds() && funds.has_peak_equity() && !funds.peak_equity().text().empty()
            && !latest_.trading_day().empty() && latest_.trading_day() >= saved.day) {
            const auto parse_opt = [](const ::common::Decimal& d) {
                return d.text().empty() ? Decimal{} : Decimal::parse(d.text());
            };
            const auto effective = Decimal::parse(funds.peak_equity().text());
            const auto net_cashflow = parse_opt(funds.deposit()) - parse_opt(funds.withdraw());
            const auto before_cashflow = effective - net_cashflow;
            if (latest_.trading_day() > saved.day) {
                const auto merged_before = saved.day.empty()
                    ? before_cashflow
                    : std::max(saved.effective, before_cashflow);
                saved = {latest_.trading_day(), merged_before, merged_before + net_cashflow};
            } else if (before_cashflow > saved.before_cashflow) {
                saved = {latest_.trading_day(), before_cashflow, effective};
            }
        }
        peak_ = std::move(saved);
    } catch (const std::exception& error) {
        peak_needs_review_ = true;
        log::error("cannot recover drawdown peak {}: {}", path.string(), error.what());
    }
}

bool LiveAccountState::save_drawdown_peak(bool active) const
{
    if (peak_needs_review_)
        return false;
    if (!peak_write_failed_ && peak_ == saved_peak_ && active == peak_active_)
        return true;
    const auto flow = directory_ / "ctp-flow";
    try {
        create_directories_durably(flow);
        replace_file_durably(
            flow / "drawdown_peak.json",
            Json{
                {"day", peak_.day},
                {"before_cashflow", peak_.before_cashflow.str()},
                {"effective", peak_.effective.str()},
                {"active", active}
            }.dump());
        saved_peak_ = peak_;
        peak_active_ = active;
        peak_write_failed_ = false;
        return true;
    } catch (const std::exception& error) {
        if (!peak_write_failed_)
            log::error("cannot persist drawdown peak in {}: {}", flow.string(), error.what());
        peak_write_failed_ = true;
        return false;
    }
}

void LiveAccountState::save_latest_close(const ::trading::DayClose& close, bool force) const
{
    const auto now = steady_now(*clock_);
    const bool immediate = force || close.trading_day() != latest_saved_day_;
    if (!immediate && latest_saved_at_ != std::chrono::steady_clock::time_point{}
        && now - latest_saved_at_ < std::chrono::seconds{1}) {
        latest_dirty_ = true;
        return;
    }
    const auto bytes = close.SerializeAsString();
    if (bytes == latest_close_bytes_) {
        latest_dirty_ = false;
        return;
    }
    try {
        create_directories_durably(directory_ / "ctp-flow");
        replace_file_durably(directory_ / "ctp-flow/latest_close.pb", bytes);
        latest_close_bytes_ = bytes;
        latest_saved_at_ = now;
        latest_saved_day_ = close.trading_day();
        latest_dirty_ = false;
    } catch (const std::exception& error) {
        log::warn("latest close snapshot could not be saved: {}", error.what());
    }
}

std::optional<::trading::DayClose> LiveAccountState::unclosed() const
{
    std::optional<::trading::DayClose> to_save;
    auto closing = observed([&](const BrokerSnapshot& state) -> std::optional<::trading::DayClose> {
        const auto basis =
            std::tuple{state.connection_generation, state.sequence, close_state_revision_};
        if (last_close_basis_ == basis) {
            if (latest_dirty_ && steady_now(*clock_) - latest_saved_at_ >= std::chrono::seconds{1})
                to_save = latest_;
            return std::nullopt;
        }
        const auto day = latest_.trading_day();
        const auto today = dashed(state.trading_day);
        if (!day.empty() && !today.empty() && today > day && !closes_.contains(day)) {
            auto result = latest_;
            attach_cancels(result);
            return result;
        }
        if (state.funds && state.positions_reconciled && !today.empty() && today >= day) {
            latest_ = close_with_valuation(state);
            attach_cancels(latest_, &state);
            to_save = latest_;
        }
        last_close_basis_ = basis;
        return std::nullopt;
    });
    if (peak_active_)
        save_drawdown_peak(true);
    if (to_save)
        save_latest_close(*to_save);
    return closing;
}

::trading::Orders LiveAccountState::orders(std::uint32_t offset, std::uint32_t limit) const
{
    return observed([&](const BrokerSnapshot& state) {
        ::trading::Orders result;
        result.set_total(state.orders.size());
        const auto end = std::min(state.orders.size(), std::size_t{offset} + limit);
        for (std::size_t index = offset; index < end; ++index)
            *result.add_orders() = wire_order(state.orders[state.orders.size() - index - 1]);
        return result;
    });
}

::trading::OrderReceipt LiveAccountState::order_receipt(
    const std::string& id,
    const OrderOrigin& origin,
    const BrokerSnapshot& state) const
{
    ::trading::OrderReceipt row;
    row.mutable_reference()->set_order_id(id);
    row.mutable_reference()->set_request_id(origin.request_id);
    row.set_trading_day(origin.day);
    row.set_broker_key(origin.broker_key);
    row.set_side(origin.side == Side::buy ? ::common::SIDE_BUY : ::common::SIDE_SELL);
    row.set_offset(wire_offset(origin.offset));
    if (!origin.strategy_instance.empty()) {
        row.set_target_sequence(origin.target_sequence);
        row.set_leg(origin.leg);
    }
    put(row.mutable_instrument(), origin.instrument);
    put(row.mutable_lots(), origin.lots);
    row.set_evidence(origin.evidence);
    row.set_state(origin.state);
    row.set_order_error(origin.order_error);
    row.set_cancel(origin.cancel);
    row.set_dispatch_error(origin.dispatch_error);
    if (origin.last_broker_cancel_error)
        row.set_last_broker_cancel_error(*origin.last_broker_cancel_error);
    Decimal filled = std::max(origin.filled, origin.recorded_fills);
    if ((origin.evidence == ::trading::RECEIPT_EVIDENCE_RECORDED
            || origin.state == ::trading::ORDER_STATE_CANCELLED)
        && state.phase == BrokerPhase::ready && identities_ready(state)
        && origin.day == dashed(state.trading_day)) {
        const auto found = std::ranges::find(state.orders, id, &BrokerOrder::order_id);
        if (found != state.orders.end() && found->broker_key == origin.broker_key
            && (origin.state != ::trading::ORDER_STATE_CANCELLED
                || (!working(found->status) && found->filled >= origin.filled))) {
            row.set_evidence(::trading::RECEIPT_EVIDENCE_BROKER);
            row.set_state(wire_state(found->status));
            filled = std::max(filled, found->filled);
            if (found->status == BrokerOrderStatus::rejected)
                row.set_order_error(found->error_code);
        }
    }
    if (row.evidence() == ::trading::RECEIPT_EVIDENCE_BROKER || filled > Decimal{})
        put(row.mutable_filled_lots(), filled);
    return row;
}

::trading::OrderReceipts LiveAccountState::order_receipts(
    const ::trading::GetOrderReceipts& query) const
{
    check_account(query.account_id());
    const auto limit = query.limit() ? query.limit() : 50;
    if (limit > 200)
        throw std::invalid_argument("receipt pages contain 1 to 200 records");
    if (query.has_leg()) {
        validate_id(query.leg().order_id());
        validate_id(query.leg().request_id());
    } else {
        validate_id(query.strategy_instance());
    }
    return observed([&](const BrokerSnapshot& state) {
        ::trading::OrderReceipts result;
        if (query.has_leg()) {
            const auto& ref = query.leg();
            const auto origin = order_origins_.find(ref.order_id());
            auto* row = result.add_receipts();
            if (origin == order_origins_.end()) {
                if (last_manual_refusal_.reference().request_id() == ref.request_id()
                    && last_manual_refusal_.reference().order_id() == ref.order_id())
                    *row = last_manual_refusal_;
                else
                    *row->mutable_reference() = ref;
            } else {
                if (origin->second.request_id != ref.request_id())
                    throw Error(ErrorCode::conflict, "order receipt request identity differs");
                *row = order_receipt(origin->first, origin->second, state);
            }
            result.set_total(row->evidence() != ::trading::RECEIPT_EVIDENCE_NO_RECORD);
            return result;
        }
        const auto instance = instance_orders_.find(query.strategy_instance());
        if (instance == instance_orders_.end())
            return result;
        result.set_total(instance->second.size());
        std::size_t position = 0;
        const auto include = [&](const std::string& id) {
            if (position++ >= query.offset()
                && static_cast<unsigned>(result.receipts_size()) < limit)
                *result.add_receipts() = order_receipt(id, order_origins_.at(id), state);
        };
        for (const auto& [id, intent] : intents_) {
            if (intent.strategy && intent.strategy->instance == instance->first) {
                if (!query.oldest_first())
                    include(id);
                result.set_outstanding(result.outstanding() + 1);
            }
        }
        if (query.oldest_first()) {
            const auto end = std::min(instance->second.size(), std::size_t{query.offset()} + limit);
            for (std::size_t i = query.offset(); i < end; ++i) {
                const auto& id = instance->second[i];
                *result.add_receipts() = order_receipt(id, order_origins_.at(id), state);
            }
            return result;
        }
        for (auto it = instance->second.rbegin();
            it != instance->second.rend() && static_cast<unsigned>(result.receipts_size()) < limit;
            ++it) {
            if (!intents_.contains(*it))
                include(*it);
        }
        return result;
    });
}

::trading::Day LiveAccountState::day(
    const std::string& trading_day,
    std::uint32_t offset,
    std::uint32_t limit,
    bool oldest_first,
    bool settled_only) const
{
    ::trading::Day result;
    const auto active_day = observed([](const BrokerSnapshot& state) {
        return state.phase == BrokerPhase::disconnected ? std::string{} : dashed(state.trading_day);
    });
    std::set<std::string> days;
    for (const auto& [day, _] : trades_)
        days.insert(day);
    for (const auto& [day, _] : closes_)
        days.insert(day);
    for (const auto& [day, _] : cancels_)
        days.insert(day);
    if (!latest_.trading_day().empty() && latest_.trading_day() != active_day)
        days.insert(latest_.trading_day());
    for (const auto& day : days)
        result.add_trading_days(day);
    if (trading_day.empty()) {
        trader_->observe([&](const BrokerSnapshot& state) {
            result.set_total(state.trades.size());
            const auto end = std::min(state.trades.size(), std::size_t{offset} + limit);
            for (std::size_t index = offset; index < end; ++index)
                *result.add_trades() = wire_trade(state.trades[state.trades.size() - index - 1]);
            const auto today = dashed(state.trading_day);
            if (!today.empty() && state.funds && state.positions_reconciled) {
                *result.mutable_close() = close_with_valuation(state);
                attach_cancels(*result.mutable_close(), &state);
            } else if (!today.empty() && latest_.trading_day() == today) {
                *result.mutable_close() = latest_;
                attach_cancels(*result.mutable_close(), &state);
            } else if (!today.empty() && cancels_.contains(today)) {
                result.mutable_close()->set_trading_day(today);
                attach_cancels(*result.mutable_close(), &state);
            }
        });
    } else {
        if (const auto found = trades_.find(trading_day); found != trades_.end()) {
            const auto& trades = found->second;
            result.set_total(trades.size());
            const auto end = std::min(trades.size(), std::size_t{offset} + limit);
            for (std::size_t index = offset; index < end; ++index)
                *result.add_trades() = trades[oldest_first ? index : trades.size() - index - 1];
        }
        if (const auto found = closes_.find(trading_day); found != closes_.end()) {
            *result.mutable_close() = found->second;
            attach_cancels(*result.mutable_close());
        } else if (oldest_first && active_day == trading_day) {
            trader_->observe([&](const BrokerSnapshot& state) {
                if (dashed(state.trading_day) == trading_day) {
                    const auto ids = recorded_ids_.find(trading_day);
                    if (offset == 0 && std::ranges::any_of(state.trades, [&](const auto& trade) {
                            return ids == recorded_ids_.end()
                                || !ids->second.contains({trade.trade_id, trade.side});
                        }))
                        throw Error(
                            ErrorCode::conflict,
                            "waiting for today's fills to be recorded");
                    if (state.funds && state.positions_reconciled)
                        *result.mutable_close() = close_with_valuation(state);
                    else if (latest_.trading_day() == trading_day)
                        *result.mutable_close() = latest_;
                    result.mutable_close()->set_trading_day(trading_day);
                    attach_cancels(*result.mutable_close(), &state);
                }
            });
        } else if (active_day != trading_day) {
            if (latest_.trading_day() == trading_day) {
                *result.mutable_close() = latest_;
                attach_cancels(*result.mutable_close());
            } else if (cancels_.contains(trading_day)) {
                result.mutable_close()->set_trading_day(trading_day);
                attach_cancels(*result.mutable_close());
            }
        }
    }
    if (settled_only && !closes_.contains(trading_day))
        result.clear_close();
    for (auto& trade : *result.mutable_trades()) {
        const auto origin = order_origins_.find(trade.order_id());
        trade.set_strategy_instance(
            origin == order_origins_.end() ? "" : origin->second.strategy_instance);
        trade.set_external(origin == order_origins_.end());
        if (!trade.strategy_instance().empty()) {
            trade.set_target_sequence(origin->second.target_sequence);
            trade.set_leg(origin->second.leg);
        }
    }
    return result;
}

::trading::Session LiveAccountState::snapshot() const
{
    return observed([&](const BrokerSnapshot& state) {
        log_broker_observations(state);
        ::trading::Session result;
        auto* policy = result.mutable_policy();
        auto* limits = policy->mutable_limits();
        put(limits->mutable_max_order_lots(), policy_->definition.limits.max_order_quantity);
        put(limits->mutable_max_gross_lots(), policy_->definition.limits.max_gross_quantity);
        put(limits->mutable_max_contract_lots(), policy_->definition.limits.max_contract_quantity);
        limits->set_max_working_orders(policy_->definition.limits.max_working_orders);
        put(policy->mutable_max_price_deviation(), policy_->definition.max_price_deviation);
        if (policy_->definition.limits.max_daily_loss > Decimal{})
            put(policy->mutable_max_daily_loss(), policy_->definition.limits.max_daily_loss);
        if (policy_->definition.limits.max_drawdown > Decimal{})
            put(policy->mutable_max_drawdown(), policy_->definition.limits.max_drawdown);
        if (policy_->definition.limits.max_margin_ratio > Decimal{})
            put(policy->mutable_max_margin_ratio(), policy_->definition.limits.max_margin_ratio);
        if (policy_->definition.limits.max_daily_cancels_per_contract > 0)
            policy->set_max_daily_cancels_per_contract(
                policy_->definition.limits.max_daily_cancels_per_contract);
        for (const auto& contract : policy_->definition.contracts) {
            const auto& terms = contract.instrument;
            auto* item = policy->add_contracts();
            put(item->mutable_instrument(), terms.id);
            item->set_product(contract.product);
            item->set_delivery_month(contract.delivery_month);
            put(item->mutable_multiplier(), terms.multiplier);
            put(item->mutable_price_tick(), terms.price_increment);
            put(item->mutable_lot_size(), terms.quantity_increment);
        }
        result.set_policy_revision(policy_->revision);
        const auto phase = state.phase == BrokerPhase::ready && !identities_ready(state)
            ? BrokerPhase::synchronizing
            : state.phase;
        result.set_broker_state(static_cast<::trading::BrokerState>(static_cast<int>(phase) + 1));
        result.set_ctp_error(state.error_code);
        result.set_trading_day(dashed(state.trading_day));
        if (authorization_ && !failed_)
            result.set_authorized_ms(authorization_->authorized_at_ms);
        result.set_positions_reconciled(state.positions_reconciled);
        result.set_recovery_required(failed_);
        const auto val = valuation(state);
        auto close = close_of(state);
        attach_cancels(close, &state);
        *result.mutable_cancels() = std::move(*close.mutable_cancels());
        if (close.has_funds()) {
            put(close.mutable_funds()->mutable_dynamic_equity(), val.dynamic_equity);
            put(close.mutable_funds()->mutable_peak_equity(), val.effective_peak);
            *result.mutable_funds() = std::move(*close.mutable_funds());
        }
        for (const auto& breach : active_risk_breaches(state, val))
            result.add_risk_breaches(breach);
        *result.mutable_positions() = std::move(*close.mutable_positions());
        for (const auto& order : state.orders)
            if (working(order.status))
                *result.add_working_orders() = wire_order(order);
        result.set_order_count(state.orders.size());
        result.set_trade_count(state.trades.size());
        for (const auto& [order, intent] : unconfirmed(state)) {
            auto* item = result.add_unconfirmed();
            item->set_id(order);
            item->set_broker_key(intent->broker_key);
            item->set_trading_day(dashed(intent->trading_day));
        }
        auto* journal = result.mutable_journal();
        journal->set_records(capacity_.records_used);
        journal->set_records_limit(capacity_.records_limit);
        journal->set_bytes(capacity_.bytes_used);
        journal->set_bytes_limit(capacity_.bytes_limit);
        journal->set_segments(capacity_.segment_count);
        for (const auto& costs : state.costs) {
            auto* item = result.add_costs();
            put(item->mutable_instrument(), costs.instrument);
            item->set_state(static_cast<::trading::CostsState>(static_cast<int>(costs.state) + 1));
            item->set_ctp_error(costs.error_code);
            if (costs.costs)
                *item->mutable_costs() = protocol::encode_costs(*costs.costs);
        }
        return result;
    });
}

} // namespace asterion::trading
