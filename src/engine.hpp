#pragma once
#include <algorithm>
#include <array>
#include <chrono>
#include <cstdint>
#include <functional>
#include <limits>
#include <optional>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>
#include "amount.hpp"
#include "size_search.hpp"
namespace arb {
using Clock=std::chrono::steady_clock;
inline I now_ms(){return std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::system_clock::now().time_since_epoch()).count();}
struct Pool{std::string id,a,b; Amount ra,rb; U fee;};
struct Update{std::string id; Amount ra,rb;};
struct Event{U seq; I asof; bool reorg; std::vector<Update> updates;};
struct Config {
    std::string base;
    std::vector<Pool> pools;
    std::vector<Amount> sizes;
    Amount fixed, min_net;
    I max_age;
    std::size_t max_routes;
    unsigned max_hops = 3;
    unsigned size_refinements = 0;
    bool reuse_quotes = false;
};
struct Leg{std::size_t pool; bool forward;};
struct Route{std::array<Leg,4> legs{}; unsigned n=0;};
struct Candidate{std::size_t route; Amount input,output,net;};
struct QuoteWork {
    U grid_probes = 0;
    U refinement_probes = 0;
    U leg_quotes = 0;
    U cache_hits = 0;
};

struct Result {
    U seq = 0;
    std::size_t evaluated = 0, positive = 0;
    std::optional<Candidate> best;
    I ns = 0;
    QuoteWork quote_work;
};
class Engine {
 Config c_; std::unordered_map<std::string,std::size_t> ids_; std::vector<Route> routes_; std::vector<std::vector<std::size_t>> index_; std::vector<U> route_mark_,pool_mark_; std::vector<std::size_t> affected_,touched_; U seq_=0; bool halted_=false;
 std::vector<std::optional<SizeQuote>> route_quotes_;
 [[noreturn]] void fail(const char* msg){halted_=true;throw std::runtime_error(msg);}
 bool route_less(std::size_t a,std::size_t b) const {const auto &x=routes_[a],&y=routes_[b];for(unsigned j=0;j<std::min(x.n,y.n);++j){const auto &i=c_.pools[x.legs[j].pool].id,&k=c_.pools[y.legs[j].pool].id;if(i!=k)return i<k;}return x.n<y.n;}
 Amount quote_route(const Route& route, Amount input, QuoteWork& work) const {
    unsigned leg_index = 0;
    for (; leg_index < route.n && input; ++leg_index) {
        const auto leg = route.legs[leg_index];
        const auto& pool = c_.pools[leg.pool];
        input = quote(input, leg.forward ? pool.ra : pool.rb, leg.forward ? pool.rb : pool.ra, pool.fee);
    }
    work.leg_quotes += leg_index;
    return input;
 }

 SizeQuote fixed_grid(const Route& route, QuoteWork& work) const {
    SizeQuote best{c_.sizes.front(), 0};
    Amount best_gross = 0;
    for (const Amount input : c_.sizes) {
        const Amount output = quote_route(route, input, work);
        if (output <= input || output - input <= best_gross) continue;
        best_gross = output - input;
        best = {input, output};
    }
    return best;
 }

 SizeQuote refined_grid(const Route& route, QuoteWork& work) const {
    SizeQuote best{c_.sizes.front(), quote_route(route, c_.sizes.front(), work)};
    std::size_t best_index = 0;
    for (std::size_t i = 1; i < c_.sizes.size(); ++i) {
        const Amount input = c_.sizes[i];
        const SizeQuote candidate{input, quote_route(route, input, work)};
        if (better_size_quote(candidate, best)) {
            best = candidate;
            best_index = i;
        }
    }
    return refine_size(c_.sizes, best_index, best, c_.size_refinements, [&](Amount input) {
        ++work.refinement_probes;
        return quote_route(route, input, work);
    });
 }

 SizeQuote best_size(std::size_t route_id, QuoteWork& work) {
    if (c_.reuse_quotes && route_quotes_[route_id]) {
        ++work.cache_hits;
        return *route_quotes_[route_id];
    }

    const auto& route = routes_[route_id];
    work.grid_probes += c_.sizes.size();
    const auto best = c_.size_refinements == 0 ? fixed_grid(route, work) : refined_grid(route, work);
    // A block's fixed cost shifts every size by the same amount. Cache signed-gross
    // ranking, then apply the current cost and minimum net when ranking this block.
    if (c_.reuse_quotes) route_quotes_[route_id] = best;
    return best;
 }

public:
 explicit Engine(Config c):c_(std::move(c)),index_(c_.pools.size()),pool_mark_(c_.pools.size()){
  if(c_.base.empty()||c_.pools.empty()||c_.sizes.empty()||!c_.min_net||c_.max_age<=0||!c_.max_routes||c_.max_hops<2||c_.max_hops>4||c_.size_refinements>max_size_refinements)throw std::invalid_argument("invalid config");
  for(Amount x:c_.sizes)if(!x)throw std::invalid_argument("zero size");
  std::sort(c_.sizes.begin(),c_.sizes.end());c_.sizes.erase(std::unique(c_.sizes.begin(),c_.sizes.end()),c_.sizes.end());
  std::unordered_map<std::string,std::vector<Leg>> adj;
  for(std::size_t i=0;i<c_.pools.size();++i){auto &p=c_.pools[i];if(p.id.empty()||p.a.empty()||p.b.empty()||p.a==p.b||!p.ra||!p.rb||p.fee>=10000||!ids_.emplace(p.id,i).second)throw std::invalid_argument("invalid or duplicate pool");adj[p.a].push_back({i,true});adj[p.b].push_back({i,false});}
  Route path;std::vector<std::string> seen{c_.base};
  std::function<void(const std::string&)> dfs=[&](const std::string& t){auto it=adj.find(t);if(it==adj.end())return;for(auto l:it->second){bool used=false;for(unsigned j=0;j<path.n;++j)if(path.legs[j].pool==l.pool)used=true;if(used)continue;const auto &p=c_.pools[l.pool];const auto &next=l.forward?p.b:p.a;
   if(next==c_.base){if(path.n<1)continue;if(routes_.size()>=c_.max_routes)throw std::runtime_error("route cap exceeded");path.legs[path.n++]=l;auto id=routes_.size();routes_.push_back(path);for(unsigned j=0;j<path.n;++j)index_[path.legs[j].pool].push_back(id);--path.n;continue;}
   if(path.n+1>=c_.max_hops||std::find(seen.begin(),seen.end(),next)!=seen.end())continue;
   path.legs[path.n++]=l;seen.push_back(next);dfs(next);seen.pop_back();--path.n;
  }};dfs(c_.base);route_mark_.resize(routes_.size());affected_.reserve(routes_.size());touched_.reserve(c_.pools.size());if(c_.reuse_quotes)route_quotes_.resize(routes_.size());
 }
 const auto& pools()const{return c_.pools;}const auto& routes()const{return routes_;}bool halted()const{return halted_;}
 Result apply(const Event& ev, I now, std::optional<Amount> dynamic_fixed_cost = std::nullopt) {
    const auto start = Clock::now();
    if (halted_) fail("halted: rebuild from authoritative snapshot");
    if (ev.reorg || seq_ == std::numeric_limits<U>::max() || ev.seq != seq_ + 1) {
        fail("reorg or noncontiguous sequence");
    }
    if (ev.asof < 0 || now < ev.asof || now - ev.asof > c_.max_age) fail("stale or future event");
    if (ev.updates.empty()) fail("empty batch");
    affected_.clear();
    touched_.clear();

    for (const auto& update : ev.updates) {
        const auto found = ids_.find(update.id);
        if (found == ids_.end() || !update.ra || !update.rb) fail("invalid pool update");
        const auto i = found->second;
        if (pool_mark_[i] == ev.seq) fail("duplicate update");
        pool_mark_[i] = ev.seq;
        touched_.push_back(i);
        for (const auto r : index_[i]) {
            if (route_mark_[r] != ev.seq) {
                route_mark_[r] = ev.seq;
                affected_.push_back(r);
            }
        }
    }
    for (std::size_t j = 0; j < touched_.size(); ++j) {
        const auto i = touched_[j];
        auto& pool = c_.pools[i];
        const auto& update = ev.updates[j];
        if (c_.reuse_quotes && (pool.ra != update.ra || pool.rb != update.rb)) {
            for (const auto r : index_[i]) route_quotes_[r].reset();
        }
        pool.ra = update.ra;
        pool.rb = update.rb;
    }
    seq_ = ev.seq;

    const Amount cost = dynamic_fixed_cost.value_or(c_.fixed);
    Result result;
    result.seq = seq_;
    result.evaluated = affected_.size();
    for (const auto route : affected_) {
        const auto size = best_size(route, result.quote_work);
        if (size.output <= size.input || size.output - size.input <= cost) continue;
        const Amount net = size.output - size.input - cost;
        if (net < c_.min_net) continue;
        ++result.positive;
        if (!result.best || net > result.best->net ||
            (net == result.best->net && route_less(route, result.best->route))) {
            result.best = Candidate{route, size.input, size.output, net};
        }
    }
    result.ns = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
    return result;
 }

};
inline Config fixture(int n,unsigned hops=3){Config c{"USD",{}, {1000,10000,50000,100000,500000},100,1,1000,100000,hops};for(int i=0;i<n;++i){auto t="T"+std::to_string(i),p="p"+std::to_string(i);c.pools.push_back({p+"-a","USD",t,100000000,100000000,30});c.pools.push_back({p+"-b","USD",t,105000000,100000000,30});if(i)c.pools.push_back({p+"-cross","T"+std::to_string(i-1),t,100000000,100000000,30});}return c;}
}
