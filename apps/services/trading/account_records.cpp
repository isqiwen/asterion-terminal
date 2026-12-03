#include "account_records.hpp"
#include <asterion/base/id.hpp>
#include <asterion/protocol/trading.hpp>
#include <asterion/system/process/child.hpp>
#include <google/protobuf/util/json_util.h>
#include <stdexcept>

namespace asterion::trading {
namespace {

std::string text(const Json& value, const char* key)
{
    auto result = value.at(key).get<std::string>();
    if (result.empty() || result.find('\0') != std::string::npos)
        throw std::invalid_argument("invalid live trading field");
    return result;
}

Offset offset_of(::common::Offset value)
{
    switch (value) {
        case ::common::OFFSET_OPEN:
            return Offset::open;
        case ::common::OFFSET_CLOSE_TODAY:
            return Offset::close_today;
        case ::common::OFFSET_CLOSE_YESTERDAY:
            return Offset::close_yesterday;
        case ::common::OFFSET_CLOSE:
            return Offset::close;
        default:
            throw std::invalid_argument("invalid open/close offset");
    }
}

const std::string& required_text(const std::string& value)
{
    if (value.empty() || value.find('\0') != std::string::npos)
        throw std::invalid_argument("invalid live trading field");
    return value;
}

bool not_sent_code(int code)
{
    // The CTP SDK's refusals (-1, -2, -3) and Asterion's own before the SDK call.
    return (code >= -3 && code <= -1) || code == broker_code::session_changed
        || code == broker_code::exposure_changed || code == broker_code::expired
        || code == broker_code::dispatch_busy || code == broker_code::permit_refused;
}

TerminalOrder terminal_order(const Json& record)
{
    require_fields(
        record,
        {"order_id",
            "broker_key",
            "trading_day",
            "status",
            "filled",
            "exchange_order_id",
            "error_code"});
    const auto status = text(record, "status");
    if (!record.at("broker_key").is_string() || !record.at("trading_day").is_string())
        throw std::invalid_argument("invalid persisted terminal order evidence");
    TerminalOrder result{
        text(record, "order_id"),
        record.at("broker_key").get<std::string>(),
        record.at("trading_day").get<std::string>(),
        status == "filled"          ? BrokerOrderStatus::filled
            : status == "cancelled" ? BrokerOrderStatus::cancelled
                                    : BrokerOrderStatus::rejected,
        Decimal::parse(text(record, "filled")),
        {},
        0
    };
    if ((status != "filled" && status != "cancelled" && status != "rejected")
        || result.filled < Decimal{}
        || (result.status == BrokerOrderStatus::rejected && result.filled != Decimal{})
        || !record.at("exchange_order_id").is_string()
        || !record.at("error_code").is_number_integer())
        throw std::invalid_argument("invalid persisted terminal order evidence");
    result.exchange_order_id = record.at("exchange_order_id").get<std::string>();
    result.error_code = record.at("error_code").get<int>();
    return result;
}

JournalEntry command_body(const AccountRequest& request, std::string_view policy_revision)
{
    JournalEntry result;
    result.body = {{"command", request.command}, {"policy_revision", policy_revision}};
    result.command_id = request.id;
    result.trace =
        {request.id, std::string(request.action()), std::string(request.order_id()), {}, {}};
    return result;
}

} // namespace

Json account_manifest(const Json& header)
{
    require_fields(header, {"manifest", "account_id", "policy_revision"});
    validate_id(text(header, "account_id"));
    validate_id(text(header, "policy_revision"));
    auto manifest = protocol::live_input(header.at("manifest"));
    if (manifest.at("account_id") != header.at("account_id"))
        throw std::invalid_argument("live account identity differs from record header");
    return manifest;
}

std::string_view status_name(BrokerOrderStatus status) noexcept
{
    switch (status) {
        case BrokerOrderStatus::submitted:
            return "submitted";
        case BrokerOrderStatus::accepted:
            return "accepted";
        case BrokerOrderStatus::partially_filled:
            return "partially_filled";
        case BrokerOrderStatus::filled:
            return "filled";
        case BrokerOrderStatus::cancelled:
            return "cancelled";
        case BrokerOrderStatus::rejected:
            return "rejected";
    }
    return "submitted";
}

AccountRequest AccountRequest::from_wire(const ::trading::Command& command)
{
    AccountRequest result;
    result.id = command.request_id();
    validate_id(result.id);
    // The current durable representation is derived once at the ingress boundary.
    // It is never parsed to obtain the typed operation below.
    result.command = protocol::decode_command(command);
    switch (command.action_case()) {
        case ::trading::Command::kSubmitOrder: {
            const auto& order = command.submit_order();
            validate_id(order.order_id());
            result.operation = SubmitOrder{
                {order.order_id(),
                    {order.instrument().exchange(), order.instrument().symbol()},
                    order.side() == ::common::SIDE_BUY ? Side::buy : Side::sell,
                    Decimal::parse(order.lots().text()),
                    Decimal::parse(order.price().text())},
                offset_of(order.offset())
            };
            break;
        }
        case ::trading::Command::kCancelOrder:
            result.operation = CancelOrder{required_text(command.cancel_order().id())};
            break;
        case ::trading::Command::kAuthorize:
            result.operation = Authorize{command.authorize().user_id()};
            break;
        case ::trading::Command::kRevoke:
            result.operation = Revoke{};
            break;
        case ::trading::Command::kResolveOrder:
            result.operation = ResolveOrder{required_text(command.resolve_order().id())};
            break;
        case ::trading::Command::kChangePolicy:
            result.operation = ChangePolicy{PolicyDefinition::from_wire(command.change_policy())};
            break;
        default:
            throw std::invalid_argument("unsupported live trading operation");
    }
    return result;
}

AccountRequest AccountRequest::from_record(const Json& command)
{
    auto result = from_wire(protocol::encode_command(command));
    // Preserve recorded content exactly for request identity comparisons.
    result.command = command;
    return result;
}

AccountRequest AccountRequest::strategy_order(SubmitOrder order, StrategyOrderSource source)
{
    // Use the same durable command encoding as manual submissions. Only the
    // C++ account entry can attach strategy attribution, outside the wire command.
    if ((order.order.side != Side::buy && order.order.side != Side::sell)
        || (order.offset != Offset::open && order.offset != Offset::close_today
            && order.offset != Offset::close_yesterday && order.offset != Offset::close))
        throw std::invalid_argument("invalid strategy order side or offset");
    ::trading::Command command;
    command.set_request_id(unique_process_id());
    auto* wire = command.mutable_submit_order();
    wire->set_order_id(order.order.id);
    wire->mutable_instrument()->set_exchange(order.order.instrument.venue);
    wire->mutable_instrument()->set_symbol(order.order.instrument.symbol);
    wire->set_side(order.order.side == Side::buy ? ::common::SIDE_BUY : ::common::SIDE_SELL);
    wire->set_offset(
        order.offset == Offset::open                  ? ::common::OFFSET_OPEN
            : order.offset == Offset::close_today     ? ::common::OFFSET_CLOSE_TODAY
            : order.offset == Offset::close_yesterday ? ::common::OFFSET_CLOSE_YESTERDAY
                                                      : ::common::OFFSET_CLOSE);
    wire->mutable_lots()->set_text(order.order.quantity.str());
    wire->mutable_price()->set_text(order.order.limit_price.str());
    auto result = from_wire(command);
    std::get<SubmitOrder>(result.operation).strategy = std::move(source);
    return result;
}

std::string_view AccountRequest::action() const noexcept
{
    struct Name
    {
        std::string_view operator()(const SubmitOrder&) const
        {
            return "submit";
        }

        std::string_view operator()(const CancelOrder&) const
        {
            return "cancel";
        }

        std::string_view operator()(const Authorize&) const
        {
            return "live_authorize";
        }

        std::string_view operator()(const Revoke&) const
        {
            return "live_revoke";
        }

        std::string_view operator()(const ResolveOrder&) const
        {
            return "live_resolve";
        }

        std::string_view operator()(const ChangePolicy&) const
        {
            return "live_policy";
        }
    };

    return std::visit(Name{}, operation);
}

std::string_view AccountRequest::order_id() const noexcept
{
    if (const auto* submit = as<SubmitOrder>())
        return submit->order.id;
    if (const auto* cancel = as<CancelOrder>())
        return cancel->order_id;
    if (const auto* resolve = as<ResolveOrder>())
        return resolve->order_id;
    return {};
}

Json Authorization::json() const
{
    return {{"authorized_at_ms", authorized_at_ms}};
}

JournalRecord parse_record(const Json& record)
{
    if (record.is_object() && record.contains("orders_terminal")) {
        require_fields(record, {"orders_terminal"});
        const auto& orders = record.at("orders_terminal");
        if (!orders.is_array() || orders.empty() || orders.size() > OrdersTerminal::batch)
            throw std::invalid_argument("invalid persisted terminal order evidence");
        OrdersTerminal result;
        for (const auto& order : orders)
            result.orders.push_back(terminal_order(order));
        return result;
    }
    if (record.is_object() && record.contains("trades_recorded")) {
        require_fields(record, {"trades_recorded"});
        const auto& trades = record.at("trades_recorded");
        if (!trades.is_array() || trades.empty() || trades.size() > TradesRecorded::batch)
            throw std::invalid_argument("invalid recorded trades");
        TradesRecorded result;
        for (const auto& trade : trades)
            result.trades.push_back(protocol::encode_trade(trade));
        return result;
    }
    if (record.is_object() && record.contains("day_closed")) {
        require_fields(record, {"day_closed"});
        DayClosed result;
        if (!google::protobuf::util::JsonStringToMessage(
                record.at("day_closed").dump(),
                &result.close)
                .ok()
            || result.close.trading_day().size() != 10)
            throw std::invalid_argument("invalid recorded day close");
        return result;
    }
    if (record.is_object() && record.contains("order_not_sent")) {
        require_fields(record, {"order_not_sent", "error_code"});
        if (!record.at("error_code").is_number_integer()
            || !not_sent_code(record.at("error_code").get<int>()))
            throw std::invalid_argument("invalid unsent live order result");
        return OrderNotSent{text(record, "order_not_sent"), record.at("error_code").get<int>()};
    }
    if (record.is_object() && record.contains("cancel_result")) {
        require_fields(record, {"cancel_result", "outcome", "error_code"});
        const auto outcome = text(record, "outcome");
        if (outcome != "dispatch_acknowledged" && outcome != "unknown")
            throw std::invalid_argument("invalid live cancellation result");
        if (!record.at("error_code").is_number_integer())
            throw std::invalid_argument("invalid live cancellation dispatch code");
        const auto code = record.at("error_code").get<int>();
        if (outcome == "dispatch_acknowledged" && code)
            throw std::invalid_argument("invalid live cancellation dispatch code");
        return CancelResult{
            text(record, "cancel_result"),
            outcome == "dispatch_acknowledged",
            code
        };
    }
    if (record.is_object() && record.contains("cancel_rejected")) {
        require_fields(record, {"cancel_rejected", "error_code"});
        if (!record.at("error_code").is_number_integer())
            throw std::invalid_argument("invalid broker cancellation rejection");
        return CancelRejected{text(record, "cancel_rejected"), record.at("error_code").get<int>()};
    }
    if (!record.is_object() || !record.contains("command"))
        throw std::invalid_argument("invalid live trading record");
    const auto& command = record.at("command");
    CommandRecord
        result{AccountRequest::from_record(command), text(record, "policy_revision"), {}, {}, {}};
    if (result.request.as<ChangePolicy>()) {
        require_fields(record, {"command", "policy_revision", "new_policy_revision"});
        result.new_policy_revision = text(record, "new_policy_revision");
        validate_id(result.new_policy_revision);
    } else if (result.request.as<Authorize>())
        require_fields(record, {"command", "policy_revision", "authorization"});
    else if (result.request.as<SubmitOrder>()) {
        if (record.contains("strategy")) {
            require_fields(
                record,
                {"command", "policy_revision", "broker_key", "trading_day", "strategy"});
            const auto& source = record.at("strategy");
            if (source.contains("weight_sizing"))
                require_fields(source, {"instance", "target_sequence", "leg", "weight_sizing"});
            else
                require_fields(source, {"instance", "target_sequence", "leg"});
            if (!source.at("target_sequence").is_number_unsigned()
                || !source.at("leg").is_number_unsigned()
                || source.at("leg").get<std::uint64_t>() >= StrategyOrderSource::max_legs)
                throw std::invalid_argument("invalid strategy order attribution");
            StrategyOrderSource origin{
                text(source, "instance"),
                source.at("target_sequence").get<std::uint64_t>(),
                source.at("leg").get<std::uint32_t>()
            };
            validate_id(origin.instance);
            if (source.contains("weight_sizing")) {
                const auto& sizing = source.at("weight_sizing");
                require_fields(sizing, {"equity", "weight", "price", "quantity"});
                origin.weight_sizing = StrategyOrderSource::WeightSizing{
                    Decimal::parse(text(sizing, "equity")),
                    Decimal::parse(text(sizing, "weight")),
                    Decimal::parse(text(sizing, "price")),
                    Decimal::parse(text(sizing, "quantity"))
                };
                if (origin.weight_sizing->equity <= Decimal{}
                    || origin.weight_sizing->price <= Decimal{})
                    throw std::invalid_argument("invalid strategy weight sizing basis");
            }
            std::get<SubmitOrder>(result.request.operation).strategy = std::move(origin);
        } else {
            require_fields(record, {"command", "policy_revision", "broker_key", "trading_day"});
        }
        result.broker_key = text(record, "broker_key");
        result.trading_day = text(record, "trading_day");
    } else
        require_fields(record, {"command", "policy_revision"});
    return result;
}

JournalEntry command_entry(const AccountRequest& request, std::string_view policy_revision)
{
    auto result = command_body(request, policy_revision);
    if (const auto* resolve = request.as<ResolveOrder>())
        result.excluded_order = resolve->order_id;
    return result;
}

JournalEntry submission_entry(
    const AccountRequest& request,
    std::string_view policy_revision,
    std::string_view broker_key,
    std::string_view trading_day)
{
    auto result = command_body(request, policy_revision);
    result.body["broker_key"] = broker_key;
    result.body["trading_day"] = trading_day;
    if (const auto& origin = request.as<SubmitOrder>()->strategy) {
        result.body["strategy"] = {
            {"instance", origin->instance},
            {"target_sequence", origin->target_sequence},
            {"leg", origin->leg}
        };
        if (origin->weight_sizing) {
            const auto& sizing = *origin->weight_sizing;
            result.body["strategy"]["weight_sizing"] = {
                {"equity", sizing.equity.str()},
                {"weight", sizing.weight.str()},
                {"price", sizing.price.str()},
                {"quantity", sizing.quantity.str()}
            };
        }
    }
    result.order_id = request.order_id();
    result.trace.broker_key = broker_key;
    return result;
}

JournalEntry policy_entry(
    const AccountRequest& request,
    std::string_view policy_revision,
    std::string_view new_policy_revision)
{
    auto result = command_body(request, policy_revision);
    result.body["new_policy_revision"] = new_policy_revision;
    return result;
}

JournalEntry authorization_entry(
    const AccountRequest& request,
    std::string_view policy_revision,
    const Authorization& authorization)
{
    auto result = command_body(request, policy_revision);
    result.body["authorization"] = authorization.json();
    return result;
}

JournalEntry entry(const OrdersTerminal& record)
{
    Json orders = Json::array();
    for (const auto& order : record.orders)
        orders.push_back(
            {{"order_id", order.order_id},
                {"broker_key", order.broker_key},
                {"trading_day", order.trading_day},
                {"status", status_name(order.status)},
                {"filled", order.filled.str()},
                {"exchange_order_id", order.exchange_order_id},
                {"error_code", order.error_code}});
    JournalEntry result;
    result.body = {{"orders_terminal", std::move(orders)}};
    return result;
}

JournalEntry entry(const OrderNotSent& record)
{
    JournalEntry result;
    result.body = {{"order_not_sent", record.order_id}, {"error_code", record.error_code}};
    result.excluded_order = record.order_id;
    result.trace.order_id = record.order_id;
    result.trace.outcome = "not_sent";
    return result;
}

JournalEntry entry(const CancelResult& record)
{
    JournalEntry result;
    result.trace.request_id = record.request_id;
    result.trace.outcome = record.acknowledged ? "dispatch_acknowledged" : "unknown";
    result.body = {
        {"cancel_result", record.request_id},
        {"outcome", result.trace.outcome},
        {"error_code", record.error_code}
    };
    return result;
}

JournalEntry entry(const CancelRejected& record)
{
    JournalEntry result;
    result.body = {{"cancel_rejected", record.order_id}, {"error_code", record.error_code}};
    result.trace.order_id = record.order_id;
    result.trace.outcome = "cancel_rejected";
    return result;
}

JournalEntry entry(const TradesRecorded& record)
{
    Json trades = Json::array();
    for (const auto& trade : record.trades)
        trades.push_back(protocol::decode_trade(trade));
    JournalEntry result;
    result.body = {{"trades_recorded", std::move(trades)}};
    result.trace.outcome = "trades_recorded";
    return result;
}

JournalEntry entry(const DayClosed& record)
{
    std::string close;
    if (!google::protobuf::util::MessageToJsonString(record.close, &close).ok())
        throw std::runtime_error("a day close could not be encoded");
    JournalEntry result;
    result.body = {{"day_closed", Json::parse(close)}};
    result.trace.outcome = "day_closed";
    return result;
}

} // namespace asterion::trading
