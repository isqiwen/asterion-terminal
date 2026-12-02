#pragma once
#include "ctp_trader.hpp"
#include <asterion/trading.pb.h>
#include <stdexcept>
#include <string>

namespace asterion::trading::account_wire {

inline ::common::Offset wire_offset(Offset offset)
{
    switch (offset) {
        case Offset::open:
            return ::common::OFFSET_OPEN;
        case Offset::close_today:
            return ::common::OFFSET_CLOSE_TODAY;
        case Offset::close_yesterday:
            return ::common::OFFSET_CLOSE_YESTERDAY;
        case Offset::close:
            return ::common::OFFSET_CLOSE;
    }
    throw std::logic_error("invalid open/close offset");
}

inline void put(::common::Decimal* field, const Decimal& value)
{
    field->set_text(value.str());
}

inline void put(::common::Instrument* field, const InstrumentId& id)
{
    field->set_exchange(id.venue);
    field->set_symbol(id.symbol);
}

// The counter's YYYYMMDD as the protocol writes trading days.
inline std::string dashed(const std::string& day)
{
    return day.empty() ? day : day.substr(0, 4) + "-" + day.substr(4, 2) + "-" + day.substr(6, 2);
}

inline ::trading::Trade wire_trade(const BrokerTrade& trade)
{
    ::trading::Trade result;
    result.set_id(trade.trade_id);
    result.set_order_id(trade.order_id);
    put(result.mutable_instrument(), trade.instrument);
    result.set_side(trade.side == Side::buy ? ::common::SIDE_BUY : ::common::SIDE_SELL);
    result.set_offset(wire_offset(trade.offset));
    put(result.mutable_lots(), trade.quantity);
    put(result.mutable_price(), trade.price);
    result.set_trading_day(dashed(trade.trading_day));
    result.set_trade_time(trade.trade_time);
    result.set_received_ms(trade.received_ms);
    return result;
}

inline ::trading::OrderState wire_state(BrokerOrderStatus status)
{
    return static_cast<::trading::OrderState>(static_cast<int>(status) + 1);
}

inline ::trading::Order wire_order(const BrokerOrder& order)
{
    ::trading::Order result;
    result.set_id(order.order_id);
    result.set_broker_key(order.broker_key);
    put(result.mutable_instrument(), order.instrument);
    result.set_side(order.side == Side::buy ? ::common::SIDE_BUY : ::common::SIDE_SELL);
    result.set_offset(wire_offset(order.offset));
    put(result.mutable_lots(), order.quantity);
    put(result.mutable_filled_lots(), order.filled);
    put(result.mutable_price(), order.limit_price);
    result.set_state(wire_state(order.status));
    result.set_ctp_error(order.error_code);
    return result;
}

// The broker's funds and positions of its trading day.
inline ::trading::DayClose close_of(const BrokerSnapshot& state)
{
    ::trading::DayClose result;
    result.set_trading_day(dashed(state.trading_day));
    if (state.funds) {
        auto* funds = result.mutable_funds();
        put(funds->mutable_balance(), state.funds->balance);
        put(funds->mutable_available(), state.funds->available);
        put(funds->mutable_margin(), state.funds->margin);
        put(funds->mutable_commission(), state.funds->commission);
        put(funds->mutable_close_profit(), state.funds->close_profit);
        put(funds->mutable_position_profit(), state.funds->position_profit);
        put(funds->mutable_pre_balance(), state.funds->pre_balance);
        put(funds->mutable_deposit(), state.funds->deposit);
        put(funds->mutable_withdraw(), state.funds->withdraw);
    }
    for (const auto& position : state.positions) {
        auto* item = result.add_positions();
        put(item->mutable_instrument(), position.instrument);
        item->set_side(position.side == Side::buy ? ::common::SIDE_BUY : ::common::SIDE_SELL);
        put(item->mutable_today_lots(), position.today);
        put(item->mutable_yesterday_lots(), position.yesterday);
        put(item->mutable_cost(), position.cost);
        put(item->mutable_profit(), position.profit);
        put(item->mutable_margin(), position.margin);
    }
    return result;
}

} // namespace asterion::trading::account_wire
