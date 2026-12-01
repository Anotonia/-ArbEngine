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
#include <boost/multiprecision/cpp_int.hpp>
namespace arb {
using U=std::uint64_t; using I=std::int64_t; using Clock=std::chrono::steady_clock;
using Wide=boost::multiprecision::uint256_t;
inline I now_ms(){return std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::system_clock::now().time_since_epoch()).count();}
struct Pool{std::string id,a,b; U ra,rb,fee;};
struct Update{std::string id; U ra,rb;};
struct Event{U seq; I asof; bool reorg; std::vector<Update> updates;};
struct Config{std::string base; std::vector<Pool> pools; std::vector<U> sizes; U fixed,min_net; I max_age; std::size_t max_routes; unsigned max_hops=3;};
struct Leg{std::size_t pool; bool forward;};
struct Route{std::array<Leg,4> legs{}; unsigned n=0;};
struct Candidate{std::size_t route; U input,output,net;};
struct Result{U seq=0; std::size_t evaluated=0,positive=0; std::optional<Candidate> best; I ns=0;};
inline U quote(U in,U rin,U rout,U fee){
 if(!in || !rin || !rout || fee>=10000) return 0;
#if defined(__SIZEOF_INT128__)
 using W=unsigned __int128; const W a=W(in)*(10000-fee), d=W(rin)*10000+a;
 if(a <= (~W(0))/rout) return U(a*rout/d);
#endif
 const Wide b=Wide(in)*(10000-fee); return (b*rout/(Wide(rin)*10000+b)).convert_to<U>();
}
class Engine {
 Config c_; std::unordered_map<std::string,std::size_t> ids_; std::vector<Route> routes_; std::vector<std::vector<std::size_t>> index_; std::vector<U> route_mark_,pool_mark_; std::vector<std::size_t> affected_,touched_; U seq_=0; bool halted_=false;
 [[noreturn]] void fail(const char* msg){halted_=true;throw std::runtime_error(msg);}
 bool route_less(std::size_t a,std::size_t b) const {const auto &x=routes_[a],&y=routes_[b];for(unsigned j=0;j<std::min(x.n,y.n);++j){const auto &i=c_.pools[x.legs[j].pool].id,&k=c_.pools[y.legs[j].pool].id;if(i!=k)return i<k;}return x.n<y.n;}
public:
 explicit Engine(Config c):c_(std::move(c)),index_(c_.pools.size()),pool_mark_(c_.pools.size()){
  if(c_.base.empty()||c_.pools.empty()||c_.sizes.empty()||!c_.min_net||c_.max_age<=0||!c_.max_routes||c_.max_hops<2||c_.max_hops>4)throw std::invalid_argument("invalid config");
  for(U x:c_.sizes)if(!x)throw std::invalid_argument("zero size");
  std::sort(c_.sizes.begin(),c_.sizes.end());c_.sizes.erase(std::unique(c_.sizes.begin(),c_.sizes.end()),c_.sizes.end());
  std::unordered_map<std::string,std::vector<Leg>> adj;
  for(std::size_t i=0;i<c_.pools.size();++i){auto &p=c_.pools[i];if(p.id.empty()||p.a.empty()||p.b.empty()||p.a==p.b||!p.ra||!p.rb||p.fee>=10000||!ids_.emplace(p.id,i).second)throw std::invalid_argument("invalid or duplicate pool");adj[p.a].push_back({i,true});adj[p.b].push_back({i,false});}
  Route path;std::vector<std::string> seen{c_.base};
  std::function<void(const std::string&)> dfs=[&](const std::string& t){auto it=adj.find(t);if(it==adj.end())return;for(auto l:it->second){bool used=false;for(unsigned j=0;j<path.n;++j)if(path.legs[j].pool==l.pool)used=true;if(used)continue;const auto &p=c_.pools[l.pool];const auto &next=l.forward?p.b:p.a;
   if(next==c_.base){if(path.n<1)continue;if(routes_.size()>=c_.max_routes)throw std::runtime_error("route cap exceeded");path.legs[path.n++]=l;auto id=routes_.size();routes_.push_back(path);for(unsigned j=0;j<path.n;++j)index_[path.legs[j].pool].push_back(id);--path.n;continue;}
   if(path.n+1>=c_.max_hops||std::find(seen.begin(),seen.end(),next)!=seen.end())continue;
   path.legs[path.n++]=l;seen.push_back(next);dfs(next);seen.pop_back();--path.n;
  }};dfs(c_.base);route_mark_.resize(routes_.size());affected_.reserve(routes_.size());touched_.reserve(c_.pools.size());
 }
 const auto& pools()const{return c_.pools;}const auto& routes()const{return routes_;}bool halted()const{return halted_;}
 Result apply(const Event& ev,I now){const auto start=Clock::now();if(halted_)fail("halted: rebuild from authoritative snapshot");if(ev.reorg||seq_==std::numeric_limits<U>::max()||ev.seq!=seq_+1)fail("reorg or noncontiguous sequence");if(ev.asof<0||now<ev.asof||now-ev.asof>c_.max_age)fail("stale or future event");if(ev.updates.empty())fail("empty batch");affected_.clear();touched_.clear();
  for(const auto &u:ev.updates){auto it=ids_.find(u.id);if(it==ids_.end()||!u.ra||!u.rb)fail("invalid pool update");auto i=it->second;if(pool_mark_[i]==ev.seq)fail("duplicate update");pool_mark_[i]=ev.seq;touched_.push_back(i);for(auto r:index_[i])if(route_mark_[r]!=ev.seq){route_mark_[r]=ev.seq;affected_.push_back(r);}}
  for(std::size_t j=0;j<touched_.size();++j){auto &p=c_.pools[touched_[j]];p.ra=ev.updates[j].ra;p.rb=ev.updates[j].rb;}seq_=ev.seq;
  Result res;res.seq=seq_;res.evaluated=affected_.size();
  for(auto ri:affected_){const auto &r=routes_[ri];std::optional<Candidate> best;for(U size:c_.sizes){U out=size;for(unsigned j=0;j<r.n&&out;++j){auto l=r.legs[j];const auto &p=c_.pools[l.pool];out=quote(out,l.forward?p.ra:p.rb,l.forward?p.rb:p.ra,p.fee);}if(out<=size||out-size<=c_.fixed)continue;U net=out-size-c_.fixed;if(net<c_.min_net)continue;if(!best||net>best->net||(net==best->net&&size<best->input))best=Candidate{ri,size,out,net};}if(best){++res.positive;if(!res.best||best->net>res.best->net||(best->net==res.best->net&&route_less(ri,res.best->route)))res.best=best;}}
  res.ns=std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now()-start).count();return res;
 }
};
inline Config fixture(int n,unsigned hops=3){Config c{"USD",{}, {1000,10000,50000,100000,500000},100,1,1000,100000,hops};for(int i=0;i<n;++i){auto t="T"+std::to_string(i),p="p"+std::to_string(i);c.pools.push_back({p+"-a","USD",t,100000000,100000000,30});c.pools.push_back({p+"-b","USD",t,105000000,100000000,30});if(i)c.pools.push_back({p+"-cross","T"+std::to_string(i-1),t,100000000,100000000,30});}return c;}
}
