`default_nettype none

module config_UART #(
    parameter [1:0]  Mode     = 2'd0,      // [0:auto | 1:hex | 2:bin]
    parameter [0:0]  AutoBaud = 1'b1,      // Lock baud divider automatically on 0x00, 0xAA header
    parameter [20:0] ComRate  = 21'd217    // Initial/fallback divider: (f_CLK / Baud) - 1
) (
    input  wire        CLK,
    input  wire        reset_n,
    input  wire        Rx,
    input  wire        CfgDonePulse,
    output reg  [31:0] WriteData,
    output wire        ComActive,
    output reg         WriteStrobe,
    output wire [7:0]  Command
);

    localparam [1:0] MODE_AUTO = 2'd0;
    localparam [1:0] MODE_HEX  = 2'd1;
    localparam [1:0] MODE_BIN  = 2'd2;

    // Inter-byte idle timeout in baud bit-times:
    //   - Mid-packet (before ConfigFSM desync): 8192 bit-times (~71 ms @ 115.2k, ~17.8 ms @ 460.8k)
    //     so host OS / FTDI USB packet boundaries never drop an active bitstream.
    //   - Post-desync tail: 32 bit-times (~3.2 bytes) so ComActive drops promptly after completion.
    localparam [12:0] BIT_TIMEOUT_ACTIVE = 13'd8191;
    localparam [12:0] BIT_TIMEOUT_TAIL   = 13'd31;

    function automatic [4:0] ASCII2HEX;
        input [7:0] ASCII;
        begin
            case (ASCII)
                8'h30: ASCII2HEX = 5'b00000;
                8'h31: ASCII2HEX = 5'b00001;
                8'h32: ASCII2HEX = 5'b00010;
                8'h33: ASCII2HEX = 5'b00011;
                8'h34: ASCII2HEX = 5'b00100;
                8'h35: ASCII2HEX = 5'b00101;
                8'h36: ASCII2HEX = 5'b00110;
                8'h37: ASCII2HEX = 5'b00111;
                8'h38: ASCII2HEX = 5'b01000;
                8'h39: ASCII2HEX = 5'b01001;
                8'h41: ASCII2HEX = 5'b01010;
                8'h61: ASCII2HEX = 5'b01010;
                8'h42: ASCII2HEX = 5'b01011;
                8'h62: ASCII2HEX = 5'b01011;
                8'h43: ASCII2HEX = 5'b01100;
                8'h63: ASCII2HEX = 5'b01100;
                8'h44: ASCII2HEX = 5'b01101;
                8'h64: ASCII2HEX = 5'b01101;
                8'h45: ASCII2HEX = 5'b01110;
                8'h65: ASCII2HEX = 5'b01110;
                8'h46: ASCII2HEX = 5'b01111;
                8'h66: ASCII2HEX = 5'b01111;
                default: ASCII2HEX = 5'b10000;
            endcase
        end
    endfunction

    localparam HIGH_NIBBLE = 1'b1, LOW_NIBBLE = 1'b0;
    reg       received_state;
    reg [3:0] high_reg;
    wire [4:0] hex_value;
    reg [7:0] hex_data;
    reg       hex_write_strobe;

    reg [20:0] com_rate_reg;
    reg [20:0] com_count;
    reg        com_tick;
    reg        idle_bit_tick;

    localparam [3:0]
        WAIT_FOR_START_BIT    = 4'd0,
        DELAY_AFTER_START_BIT = 4'd1,
        GET_BIT_0             = 4'd2,
        GET_BIT_1             = 4'd3,
        GET_BIT_2             = 4'd4,
        GET_BIT_3             = 4'd5,
        GET_BIT_4             = 4'd6,
        GET_BIT_5             = 4'd7,
        GET_BIT_6             = 4'd8,
        GET_BIT_7             = 4'd9,
        GET_STOP_BIT          = 4'd10;

    reg [3:0] com_state;
    reg [7:0] received_word;
    reg       rx_sync_0;
    reg       rx_local;
    reg       rx_prev;

    reg [23:0] id_reg;
    reg [7:0]  command_reg;
    reg [7:0]  data_reg;
    wire [7:0] received_byte;

    localparam [2:0]
        IDLE         = 3'd0,
        HDR_STAGE_0  = 3'd1,  // AutoBaud=1: measure 9*T_bit low of 0x00 | AutoBaud=0: GET_ID_00
        HDR_STAGE_1  = 3'd2,  // AutoBaud=1: wait for start bit of 0xAA  | AutoBaud=0: GET_ID_AA
        AB_MEAS_AA   = 3'd3,  // AutoBaud=1: measure 8*T_bit across 0xAA
        GET_ID_FF    = 3'd4,
        GET_COMMAND  = 3'd5,
        EVAL_COMMAND = 3'd6,
        GET_DATA     = 3'd7;

    reg [2:0]  present_state;
    reg [23:0] ab_cnt;
    reg [1:0]  ab_rise_idx;

    reg        rx_timeout;
    reg [12:0] bit_timeout_cnt;
    reg        desync_seen_q;

    localparam [1:0] WORD_0 = 2'd0, WORD_1 = 2'd1, WORD_2 = 2'd2, WORD_3 = 2'd3;
    reg [1:0] get_word_state;

    reg local_write_strobe;
    reg byte_write_strobe;

    // 2-FF asynchronous CDC synchronizer + edge detector on external UART Rx
    always @(posedge CLK, negedge reset_n) begin : P_sync
        if (!reset_n) begin
            rx_sync_0 <= 1'b1;
            rx_local  <= 1'b1;
            rx_prev   <= 1'b1;
        end else begin
            rx_sync_0 <= Rx;
            rx_local  <= rx_sync_0;
            rx_prev   <= rx_local;
        end
    end

    wire rx_fall = rx_prev && !rx_local;
    wire rx_rise = !rx_prev && rx_local;

    // While AutoBaud is measuring 0x00 and 0xAA, hold byte sampler parked in WAIT_FOR_START_BIT
    wire ab_capturing = AutoBaud && (
        (present_state == IDLE)        ||
        (present_state == HDR_STAGE_0) ||
        (present_state == HDR_STAGE_1) ||
        (present_state == AB_MEAS_AA)
    );

    // Auto-baud combinational arithmetic on single shared 24-bit ab_cnt:
    //   - During HDR_STAGE_0 (0x00 = 9*T_bit low), com_rate_reg caches (N_zero >> 3) ~= (9/8)*T_bit.
    //   - At 4th rising edge of 0xAA (t = 8*T_bit), rounded T_bit = (ab_cnt + 4) >> 3, and
    //     expected (9/8)*T_bit = (ab_cnt >> 3) + (ab_cnt >> 6), checked within +/-(T_bit/8 + 2).
    wire [24:0] ab_rounded    = {1'b0, ab_cnt} + 25'd4;
    wire [20:0] ab_t_bit      = ab_rounded[23:3];
    wire [23:0] ab_exp_9div8  = {3'd0, ab_cnt[23:3]} + {6'd0, ab_cnt[23:6]};
    wire [23:0] ab_tol        = {6'd0, ab_cnt[23:6]} + 24'd2;
    wire [23:0] ab_cached_ref = {3'd0, com_rate_reg};
    wire        ab_aa_match   = (ab_cnt >= 24'd64) &&
                                ((ab_cached_ref + ab_tol) >= ab_exp_9div8) &&
                                ((ab_exp_9div8 + ab_tol) >= ab_cached_ref);
    wire [33:0] ab_wait_limit = {1'b0, com_rate_reg, 12'hFFF};
    wire [24:0] ab_aa_limit   = {com_rate_reg, 4'b0000};

    // Baud rate generator & idle bit-time prescaler (reuses com_count between bytes)
    always @(posedge CLK, negedge reset_n) begin : P_com_en
        if (!reset_n) begin
            com_count     <= 21'd0;
            com_tick      <= 1'b0;
            idle_bit_tick <= 1'b0;
        end else begin
            com_tick      <= 1'b0;
            idle_bit_tick <= 1'b0;

            if (ab_capturing) begin
                com_count <= com_rate_reg >> 1;
            end else if (com_state == WAIT_FOR_START_BIT) begin
                if (rx_local == 1'b0) begin
                    com_count <= com_rate_reg >> 1;
                end else if (present_state != IDLE) begin
                    if (com_count == 21'd0) begin
                        com_count     <= com_rate_reg;
                        idle_bit_tick <= 1'b1;
                    end else begin
                        com_count <= com_count - 21'd1;
                    end
                end else begin
                    com_count <= com_rate_reg >> 1;
                end
            end else if (com_count == 21'd0) begin
                com_count <= com_rate_reg;
                com_tick  <= 1'b1;
            end else begin
                com_count <= com_count - 21'd1;
            end
        end
    end

    // Byte-level 8N1 UART deserializer
    always @(posedge CLK, negedge reset_n) begin : P_COM
        if (!reset_n) begin
            com_state     <= WAIT_FOR_START_BIT;
            received_word <= 8'b0;
            command_reg   <= 8'b0;
            data_reg      <= 8'b0;
        end else if (ab_capturing) begin
            com_state <= WAIT_FOR_START_BIT;
        end else begin
            case (com_state)
                WAIT_FOR_START_BIT: begin
                    if ((rx_local == 1'b0) && ((present_state != IDLE) || rx_fall)) begin
                        com_state     <= DELAY_AFTER_START_BIT;
                        received_word <= 8'b0;
                    end
                end
                DELAY_AFTER_START_BIT: if (com_tick) com_state <= GET_BIT_0;
                GET_BIT_0: if (com_tick) begin com_state <= GET_BIT_1; received_word[0] <= rx_local; end
                GET_BIT_1: if (com_tick) begin com_state <= GET_BIT_2; received_word[1] <= rx_local; end
                GET_BIT_2: if (com_tick) begin com_state <= GET_BIT_3; received_word[2] <= rx_local; end
                GET_BIT_3: if (com_tick) begin com_state <= GET_BIT_4; received_word[3] <= rx_local; end
                GET_BIT_4: if (com_tick) begin com_state <= GET_BIT_5; received_word[4] <= rx_local; end
                GET_BIT_5: if (com_tick) begin com_state <= GET_BIT_6; received_word[5] <= rx_local; end
                GET_BIT_6: if (com_tick) begin com_state <= GET_BIT_7; received_word[6] <= rx_local; end
                GET_BIT_7: if (com_tick) begin com_state <= GET_STOP_BIT; received_word[7] <= rx_local; end
                GET_STOP_BIT: if (com_tick) com_state <= WAIT_FOR_START_BIT;
                default: com_state <= WAIT_FOR_START_BIT;
            endcase

            if (com_state == GET_STOP_BIT && com_tick == 1'b1) begin
                case (present_state)
                    GET_COMMAND: command_reg <= received_word;
                    GET_DATA:    data_reg    <= received_word;
                    default: ;
                endcase
            end
        end
    end

    // Packet framing & Auto-Baud FSM
    always @(posedge CLK, negedge reset_n) begin : P_FSM
        if (!reset_n) begin
            present_state <= IDLE;
            com_rate_reg  <= ComRate;
            id_reg        <= 24'b0;
            ab_cnt        <= 24'd0;
            ab_rise_idx   <= 2'd0;
        end else begin
            case (present_state)
                IDLE: begin
                    if (AutoBaud) begin
                        if (rx_fall) begin
                            ab_cnt        <= 24'd1;
                            present_state <= HDR_STAGE_0;
                        end
                    end else begin
                        com_rate_reg <= ComRate;
                        if (com_state == WAIT_FOR_START_BIT && rx_fall) begin
                            present_state <= HDR_STAGE_0;
                        end
                    end
                end

                HDR_STAGE_0: begin
                    if (AutoBaud) begin
                        // Measure 9*T_bit continuous low duration of Byte 0 (0x00)
                        if (!rx_local) begin
                            if (ab_cnt == 24'hFF_FFFF) begin
                                present_state <= IDLE;
                            end else begin
                                ab_cnt <= ab_cnt + 24'd1;
                            end
                        end else begin
                            if (ab_cnt >= 24'd72) begin
                                com_rate_reg  <= ab_cnt[23:3];
                                ab_cnt        <= 24'd0;
                                present_state <= HDR_STAGE_1;
                            end else begin
                                present_state <= IDLE;
                            end
                        end
                    end else begin
                        if (rx_timeout) begin
                            present_state <= IDLE;
                        end else if (com_state == GET_STOP_BIT && com_tick) begin
                            id_reg[23:16] <= received_word;
                            present_state <= HDR_STAGE_1;
                        end
                    end
                end

                HDR_STAGE_1: begin
                    if (AutoBaud) begin
                        // Wait across 0x00 stop bit (and any USB gap) for start bit of Byte 1 (0xAA)
                        if (rx_fall) begin
                            ab_cnt        <= 24'd1;
                            ab_rise_idx   <= 2'd0;
                            present_state <= AB_MEAS_AA;
                        end else if (({10'd0, ab_cnt} >= ab_wait_limit) || (ab_cnt == 24'hFF_FFFF)) begin
                            present_state <= IDLE;
                        end else begin
                            ab_cnt <= ab_cnt + 24'd1;
                        end
                    end else begin
                        if (rx_timeout) begin
                            present_state <= IDLE;
                        end else if (com_state == GET_STOP_BIT && com_tick) begin
                            id_reg[15:8]  <= received_word;
                            present_state <= GET_ID_FF;
                        end
                    end
                end

                AB_MEAS_AA: begin
                    // Measure exact 8*T_bit from start-bit falling edge to 4th rising edge of 0xAA
                    if (rx_rise) begin
                        if (ab_rise_idx == 2'd0) begin
                            if ((ab_cnt >= ab_cached_ref) && (ab_cnt <= {1'b0, com_rate_reg, 2'b00})) begin
                                ab_rise_idx <= 2'd1;
                                ab_cnt      <= ab_cnt + 24'd1;
                            end else begin
                                present_state <= IDLE;
                            end
                        end else if (ab_rise_idx < 2'd3) begin
                            ab_rise_idx <= ab_rise_idx + 2'd1;
                            ab_cnt      <= ab_cnt + 24'd1;
                        end else begin
                            if (ab_aa_match) begin
                                com_rate_reg  <= ab_t_bit - 21'd1;
                                id_reg[23:8]  <= 16'h00AA;
                                present_state <= GET_ID_FF;
                            end else begin
                                present_state <= IDLE;
                            end
                        end
                    end else if (({1'b0, ab_cnt} > ab_aa_limit) || (ab_cnt == 24'hFF_FFFF)) begin
                        present_state <= IDLE;
                    end else begin
                        ab_cnt <= ab_cnt + 24'd1;
                    end
                end

                GET_ID_FF: begin
                    if (rx_timeout) begin
                        present_state <= IDLE;
                    end else if (com_state == GET_STOP_BIT && com_tick) begin
                        id_reg[7:0]   <= received_word;
                        present_state <= GET_COMMAND;
                    end
                end

                GET_COMMAND: begin
                    if (rx_timeout) begin
                        present_state <= IDLE;
                    end else if (com_state == GET_STOP_BIT && com_tick) begin
                        present_state <= EVAL_COMMAND;
                    end
                end

                EVAL_COMMAND: begin
                    if (id_reg == 24'h00AAFF &&
                        (command_reg[6:0] == 7'h01 || command_reg[6:0] == 7'h02)) begin
                        present_state <= GET_DATA;
                    end else begin
                        present_state <= IDLE;
                    end
                end

                GET_DATA: begin
                    if (rx_timeout) begin
                        present_state <= IDLE;
                    end
                end

                default: begin
                    present_state <= IDLE;
                end
            endcase
        end
    end

    assign Command = command_reg;

    generate
        if (Mode == MODE_AUTO || Mode == MODE_HEX) begin : gen_L_hexmode
            assign hex_value = ASCII2HEX(received_word);
            always @(posedge CLK, negedge reset_n) begin
                if (!reset_n) begin
                    received_state   <= HIGH_NIBBLE;
                    hex_data         <= 8'b0;
                    high_reg         <= 4'b0;
                    hex_write_strobe <= 1'b0;
                end else begin
                    if (present_state != GET_DATA) begin
                        received_state <= HIGH_NIBBLE;
                    end else if (com_state == GET_STOP_BIT && com_tick == 1'b1 && hex_value[4] == 1'b0) begin
                        if (received_state == HIGH_NIBBLE) begin
                            received_state <= LOW_NIBBLE;
                        end else begin
                            received_state <= HIGH_NIBBLE;
                        end
                    end

                    if (present_state == GET_DATA && com_state == GET_STOP_BIT && com_tick == 1'b1 && hex_value[4] == 1'b0) begin
                        if (received_state == HIGH_NIBBLE) begin
                            high_reg         <= hex_value[3:0];
                            hex_write_strobe <= 1'b0;
                        end else begin
                            hex_data         <= {high_reg, hex_value[3:0]};
                            hex_write_strobe <= 1'b1;
                        end
                    end else begin
                        hex_write_strobe <= 1'b0;
                    end
                end
            end
        end else begin : gen_no_hexmode
            assign hex_value = 5'b10000;
            always @(*) begin
                received_state   = HIGH_NIBBLE;
                hex_data         = 8'b0;
                high_reg         = 4'b0;
                hex_write_strobe = 1'b0;
            end
        end
    endgenerate

    always @(posedge CLK, negedge reset_n) begin : P_bus
        if (!reset_n) begin
            local_write_strobe <= 1'b0;
            byte_write_strobe  <= 1'b0;
        end else begin
            if (present_state == EVAL_COMMAND) begin
                local_write_strobe <= 1'b0;
            end else if (present_state == GET_DATA && com_state == GET_STOP_BIT && com_tick == 1'b1) begin
                local_write_strobe <= 1'b1;
            end else begin
                local_write_strobe <= 1'b0;
            end

            if (Mode == MODE_BIN || (Mode == MODE_AUTO && command_reg[7] == 1'b0)) begin
                byte_write_strobe <= local_write_strobe;
            end else begin
                byte_write_strobe <= hex_write_strobe;
            end
        end
    end

    always @(posedge CLK, negedge reset_n) begin : P_WordMode
        if (!reset_n) begin
            get_word_state <= WORD_0;
            WriteData      <= 32'b0;
            WriteStrobe    <= 1'b0;
        end else begin
            if (present_state == EVAL_COMMAND) begin
                get_word_state <= WORD_0;
                WriteData      <= 32'b0;
            end else begin
                case (get_word_state)
                    WORD_0: if (byte_write_strobe) begin WriteData[31:24] <= received_byte; get_word_state <= WORD_1; end
                    WORD_1: if (byte_write_strobe) begin WriteData[23:16] <= received_byte; get_word_state <= WORD_2; end
                    WORD_2: if (byte_write_strobe) begin WriteData[15:8]  <= received_byte; get_word_state <= WORD_3; end
                    WORD_3: if (byte_write_strobe) begin WriteData[7:0]   <= received_byte; get_word_state <= WORD_0; end
                    default: get_word_state <= WORD_0;
                endcase
            end

            if (byte_write_strobe == 1'b1 && get_word_state == WORD_3) begin
                WriteStrobe <= 1'b1;
            end else begin
                WriteStrobe <= 1'b0;
            end
        end
    end

    assign received_byte = (Mode == MODE_BIN || (Mode == MODE_AUTO && command_reg[7] == 1'b0)) ? data_reg : hex_data;
    assign ComActive     = (present_state == GET_DATA) ? 1'b1 : 1'b0;

    // Baud-relative inter-byte idle timeout
    wire [12:0] bit_timeout_limit = desync_seen_q ? BIT_TIMEOUT_TAIL : BIT_TIMEOUT_ACTIVE;

    always @(posedge CLK, negedge reset_n) begin : P_TimeOut
        if (!reset_n) begin
            bit_timeout_cnt <= 13'd0;
            rx_timeout      <= 1'b0;
            desync_seen_q   <= 1'b0;
        end else begin
            if (present_state != GET_DATA) begin
                desync_seen_q <= 1'b0;
            end else if (CfgDonePulse) begin
                desync_seen_q <= 1'b1;
            end

            if (present_state == IDLE || ab_capturing || com_state != WAIT_FOR_START_BIT || !rx_local) begin
                bit_timeout_cnt <= 13'd0;
                rx_timeout      <= 1'b0;
            end else if (idle_bit_tick) begin
                if (bit_timeout_cnt >= bit_timeout_limit) begin
                    rx_timeout <= 1'b1;
                end else begin
                    bit_timeout_cnt <= bit_timeout_cnt + 13'd1;
                    rx_timeout      <= 1'b0;
                end
            end
        end
    end

endmodule
`resetall
