#pragma once

#include <json/json.h>

#include <memory>
#include <stdexcept>
#include <string>
#include <string_view>

namespace arb::json {

inline Json::Value parse(std::string_view input) {
    if (input.empty() || input.find('\0') != std::string_view::npos) {
        throw std::runtime_error("invalid JSON document");
    }
    Json::CharReaderBuilder options;
    Json::CharReaderBuilder::strictMode(&options.settings_);
    options["collectComments"] = false;
    options["skipBom"] = false;
    options["stackLimit"] = 32;
    const std::unique_ptr<Json::CharReader> reader(options.newCharReader());
    Json::Value document;
    std::string errors;
    try {
        if (reader->parse(input.data(), input.data() + input.size(), &document, &errors)) {
            return document;
        }
    } catch (const Json::Exception&) {
        throw std::runtime_error("invalid JSON document");
    }
    // A feed response can contain untrusted text or echo endpoint credentials.
    throw std::runtime_error("invalid JSON document");
}

inline std::string serialize(const Json::Value& value) {
    Json::StreamWriterBuilder options;
    options["indentation"] = "";
    return Json::writeString(options, value);
}

} // namespace arb::json
