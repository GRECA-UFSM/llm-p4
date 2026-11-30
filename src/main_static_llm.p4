/* -*- P4_16 -*- */
/*
 * main_static_llm.p4
 *
 * Static-interval INT telemetry with LLM-driven DSCP marking.
 * Based on DINT (Brum et al., NetSoft 2023) static baseline.
 *
 * Case Study 1: Elephant Flow Detection and Mitigation
 *
 * Data plane responsibilities:
 *   1. IPv4/UDP forwarding (ipv4_lpm table)
 *   2. Per-flow byte counting via CRC16 hash of 5-tuple (registers)
 *   3. Periodic telemetry export at tel_insertion_window intervals
 *   4. Clone-to-monitor for telemetry delivery to controller
 *   5. DSCP marking table (dscp_marking) — populated by LLM controller
 *      to mark elephant flows with TOS=0x20 (CS1/scavenger)
 *
 * The dscp_marking table is the enforcement point for LLM decisions.
 * It uses exact match on (src_addr, dst_addr, src_port, dst_port).
 * Actions: set_dscp (mark), drop (block), allow_flow (no-op).
 * Default: NoAction (pass-through when no rule installed).
 */
#include <core.p4>
#include <v1model.p4>

#include "include/headers.p4"
#include "include/parsers.p4"
#include "include/checksum.p4"

const bit<48> tel_insertion_window = 10000000; // 10 Seg = 10000000 microseg


/*************************************************************************
*********************** R E G I S T E R S  ***********************************
*************************************************************************/


register<bit<32>>(MAX_FLOWS) pres_byte_cnt_reg;
register<bit<32>>(MAX_FLOWS) packets_cnt_reg;

register<time_t>(1) global_window_start_reg;       // start of current telemetry window (single global value)
register<bit<32>>(1) global_window_id_reg;          // incremented each window (single global value)
register<bit<32>>(MAX_FLOWS) flow_last_export_reg;  // last window_id in which this flow exported
register<time_t>(MAX_FLOWS) flow_first_seen_reg;    // first packet timestamp per flow


/*************************************************************************
**************  I N G R E S S   P R O C E S S I N G   *******************
*************************************************************************/


control MyIngress(inout headers hdr,
                  inout metadata meta,
                  inout standard_metadata_t standard_metadata) {

    action drop() {
        mark_to_drop(standard_metadata);
    }

    action ipv4_forward(mac_addr_t dst_addr, egress_spec_t port) {
        standard_metadata.egress_spec = port;
        hdr.ethernet.src_addr = hdr.ethernet.dst_addr;
        hdr.ethernet.dst_addr = dst_addr;
        hdr.ipv4.ttl = hdr.ipv4.ttl - 1;
    }

    table ipv4_lpm {
        key = {
            hdr.ipv4.dst_addr: lpm;
        }
        actions = {
            ipv4_forward;
            drop;
            NoAction;
        }
        size = 1024;
        default_action = drop();
    }

    action clone_pkt() {
        meta.cloned = 1;
        clone_preserving_field_list(CloneType.I2E, REPORT_MIRROR_SESSION_ID, COPY_INDEX);
    }

    table clone_I2E{
        key = {
            hdr.ipv4.dst_addr: lpm;
        }
        actions = {
            clone_pkt;
            NoAction;
        }
        size = 1024;
    }


    action five_tuple_hash(){
        hash(meta.flow_id,
        HashAlgorithm.crc16,
        (bit<16>)0,
        {
            hdr.ipv4.src_addr,
            hdr.udp.src_port,
            hdr.ipv4.dst_addr,
            hdr.udp.dst_port,
            hdr.ipv4.protocol
        },
        (bit<16>)0XFFFF
        );
    }

    /* --- DSCP Marking (controlled by LLM controller via CLI/runtime) --- */
    action set_dscp(bit<8> tos_value) {
        hdr.ipv4.tos = tos_value;
    }

    action allow_flow() {
        /* no-op: forward without modification */
    }

    table dscp_marking {
        key = {
            hdr.ipv4.src_addr:  exact;
            hdr.ipv4.dst_addr:  exact;
            hdr.udp.src_port:   exact;
            hdr.udp.dst_port:   exact;
        }
        actions = {
            set_dscp;
            drop;
            allow_flow;
            NoAction;
        }
        size = 1024;
        default_action = NoAction();
    }

    apply {
        if (hdr.ipv4.isValid()){
            ipv4_lpm.apply();
            if(hdr.udp.isValid()){
                five_tuple_hash();

                /* Apply LLM-driven DSCP marking rules (if any) */
                dscp_marking.apply();

                bit<32> amt_packets;
                bit<32> amt_bytes;

                packets_cnt_reg.read(amt_packets, meta.flow_id);
                amt_packets = amt_packets+1;
                packets_cnt_reg.write(meta.flow_id, amt_packets);

                pres_byte_cnt_reg.read(amt_bytes, meta.flow_id);
                amt_bytes = amt_bytes+standard_metadata.packet_length;
                pres_byte_cnt_reg.write(meta.flow_id, amt_bytes);

                time_t now = standard_metadata.ingress_global_timestamp;

                /* Track flow first seen time (set once, never updated) */
                time_t first_seen;
                flow_first_seen_reg.read(first_seen, meta.flow_id);
                if(first_seen == 0){
                    first_seen = now;
                    flow_first_seen_reg.write(meta.flow_id, now);
                }

                /* ============ GLOBAL TELEMETRY WINDOW ============
                 * A single global timer controls when ALL flows export.
                 * The first packet after the window expires advances
                 * global_window_id. Each flow exports once per window. */
                time_t window_start;
                global_window_start_reg.read(window_start, 0);
                bit<32> window_id;
                global_window_id_reg.read(window_id, 0);

                /* Initialize global timer on very first packet */
                if(window_start == 0){
                    global_window_start_reg.write(0, now);
                    window_start = now;
                    global_window_id_reg.write(0, 1);
                    window_id = 1;
                }

                /* Check if global window has elapsed */
                if(now - window_start >= tel_insertion_window){
                    /* Advance to new window */
                    window_id = window_id + 1;
                    global_window_id_reg.write(0, window_id);
                    global_window_start_reg.write(0, now);
                }

                /* Check if THIS flow already exported in the current window */
                bit<32> flow_last_win;
                flow_last_export_reg.read(flow_last_win, meta.flow_id);

                if(flow_last_win < window_id && window_id > 1){
                    /* This flow has not exported in the current window yet */
                    meta.insert_tel = 1;
                    meta.last_time = first_seen;
                    meta.curr_time = now;
                    flow_last_export_reg.write(meta.flow_id, window_id);
                }

                if(hdr.telemetry.isValid() || meta.insert_tel == 1)
                    clone_I2E.apply();
            }
        }
    }
}

/*************************************************************************
****************  E G R E S S   P R O C E S S I N G   *******************
*************************************************************************/


void insert_telemetry(inout headers hdr, inout metadata meta, in bit<32> pres_amt_bytes){
        if(!hdr.telemetry.isValid()){
            hdr.ethernet.ether_type = TYPE_TELEMETRY;

            hdr.telemetry.setValid();
            hdr.telemetry.hop_cnt = 0;
            hdr.telemetry.next_header_type = TYPE_IPV4;
            hdr.telemetry.telemetry_data_sz = TEL_DATA_SZ;
            hdr.telemetry.flow_id = meta.flow_id;
        }

        if(hdr.telemetry.hop_cnt < MAX_HOPS){
            hdr.telemetry.hop_cnt = hdr.telemetry.hop_cnt + 1;

            hdr.tel_data.push_front(1);
            hdr.tel_data[0].setValid();

            if (hdr.telemetry.hop_cnt == 1)
                hdr.tel_data[0].bos = 1;
            else
                hdr.tel_data[0].bos = 0;

            hdr.tel_data[0].sw_id = meta.sw_id;
            if(hdr.telemetry.hop_cnt>1)
                hdr.tel_data[0].amt_bytes = pres_amt_bytes - (bit<32>)(hdr.telemetry.hop_cnt-1)*(TEL_DATA_SZ) - TEL_H_SZ;
            else
                hdr.tel_data[0].amt_bytes = pres_amt_bytes;

            hdr.tel_data[0].last_time = meta.last_time;
            hdr.tel_data[0].curr_time = meta.curr_time; // (bit<64>)(now - previous_insertion);

            pres_byte_cnt_reg.write(meta.flow_id, 0);
        }
}



control MyEgress(inout headers hdr,
                 inout metadata meta,
                 inout standard_metadata_t standard_metadata) {

    action set_sw_id(bit<7> sw_id){
        meta.sw_id = sw_id;
    }

    table sw_id{
        actions = {
            set_sw_id;
            NoAction;
        }

        default_action = NoAction();
    }


    action drop() {
        mark_to_drop(standard_metadata);
    }


    action clone_forward(mac_addr_t dst_addr, egress_spec_t port){
        hdr.ethernet.src_addr = hdr.ethernet.dst_addr;
        hdr.ethernet.dst_addr = dst_addr;
        standard_metadata.egress_spec = port;
        hdr.ipv4.ttl = hdr.ipv4.ttl - 1;
    }


    table clone_lpm{
        key = {
            hdr.ipv4.dst_addr: lpm;
        }
        actions = {
            clone_forward;
            drop;
            NoAction;
        }
        size = 1024;
        default_action = drop();
    }


    apply{
        if(hdr.ipv4.isValid() && hdr.udp.isValid()){
            sw_id.apply();

            bit<32> amt_bytes;
            pres_byte_cnt_reg.read(amt_bytes, meta.flow_id);

            if(standard_metadata.instance_type == PKT_INSTANCE_TYPE_INGRESS_CLONE){
                clone_lpm.apply();

                 /** Collects metadata */
                if(meta.insert_tel == 1)
                    insert_telemetry(hdr, meta, amt_bytes);

                bit<32> truncate_sz = HEADERS_SZ+(bit<32>)hdr.telemetry.hop_cnt*TEL_DATA_SZ;

                truncate(truncate_sz); // Remove user data from clone packet
                hdr.ipv4.total_len = 28;
                hdr.udp.len = 8;
            }else if(standard_metadata.instance_type == PKT_INSTANCE_TYPE_NORMAL){
                // If switch is a transit switch, check if telemetry needs to be added
                // If its a sink switch, remove telemetry headers
                if(meta.cloned == 0 && meta.insert_tel == 1)
                    insert_telemetry(hdr, meta, amt_bytes);
                else if(meta.cloned == 1){
                    hdr.telemetry.setInvalid();
                    hdr.tel_data.pop_front(MAX_HOPS);
                    hdr.ethernet.ether_type = TYPE_IPV4;
                }
            }
        }
    }
}



/*************************************************************************
***********************  S W I T C H  *******************************
*************************************************************************/

V1Switch(
MyParser(),
MyVerifyChecksum(),
MyIngress(),
MyEgress(),
MyComputeChecksum(),
MyDeparser()
) main;
