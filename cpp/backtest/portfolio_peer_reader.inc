peer::Book read_peer_book(const J& ref, const std::vector<Source>& sources,
                          const selection::FeatureReader& features, const std::string& order,
                          std::int64_t start, std::int64_t end) {
    const fs::path path = ref.at("path").get<std::string>();
    require(ref.is_object() && ref.size() == 3 && !fs::is_symlink(path) && fs::is_regular_file(path),
            "invalid primary book descriptor");
    auto size = fs::file_size(path);
    require(size > 0 && size <= 64U * 1024 * 1024, "primary book size outside bounds");
    std::ifstream input(path, std::ios::binary);
    std::string bytes(size, '\0');
    require(input.read(bytes.data(), static_cast<std::streamsize>(size)) && input.peek() == EOF &&
            sha(bytes) == ref.at("sha256"), "primary book checksum differs");
    const auto doc = J::from_msgpack(bytes);
    require(doc.at("schema") == "grid-primary-positions-v1" && doc.at("id") == ref.at("config_id") &&
            doc.at("order") == order && doc.at("start_ms") == start && doc.at("end_ms") == end &&
            doc.at("sources").size() == sources.size() && doc.at("positions").size() == sources.size(),
            "incompatible primary book");
    peer::Book book;
    book.markets.resize(sources.size());
    std::map<std::string, std::size_t> asset_ids;
    for (std::size_t i=0; i<sources.size(); ++i) {
        require(doc.at("sources").at(i) == sources[i].id, "primary book market order differs");
        auto feature = features.source_index(sources[i].id, sources[i].sha256);
        const auto [asset, added] = asset_ids.try_emplace(features.asset_id(feature), asset_ids.size());
        if (added) book.assets.emplace_back();
        auto previous = start-1;
        const auto& rows = doc.at("positions").at(i);
        require(rows.is_array(), "invalid primary intervals");
        for (const auto& row : rows) {
            require(row.is_array() && row.size()==2 && row[0].is_number_unsigned() &&
                    row[1].is_number_unsigned(), "invalid primary opening or closing time");
            auto first=row[0].get<std::int64_t>(), last=row[1].get<std::int64_t>();
            require(first>=start && first>previous && first<last && last<=end, "invalid primary chronology");
            book.markets[i].emplace_back(first,last);
            book.assets[asset->second].emplace_back(first,last);
            previous=last;
        }
    }
    book.merge_assets();
    return book;
}
