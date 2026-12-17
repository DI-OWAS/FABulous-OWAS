`default_nettype none

module ConfigFSM #(
    parameter integer NumberOfRows = 16,
    parameter integer RowSelectWidth = 5,
    parameter integer FrameBitsPerRow = 32,
    parameter integer desync_flag = 20
) (
    input wire CLK,
    input wire reset_n,
    input wire [31:0] write_data,
    input wire write_strobe,
    input wire fsm_reset,
    output reg [FrameBitsPerRow-1:0] frame_address_register,
    output reg long_frame_strobe,
    output reg [RowSelectWidth-1:0] row_select,
    output wire [1:0] fsm_state_o,
    output reg cfg_done_pulse_o,
    output wire cfg_ready_o
);

    reg frame_strobe;
    reg [4:0] row_index;

    localparam [1:0]
        UNSYNCED         = 2'd0,
        SYNC_HEADER      = 2'd1,
        WRITE_FRAME_DATA = 2'd2,
        WAIT_STROBE      = 2'd3;
    localparam [31:0] SYNC_HEADER_PATTERN = 32'hFAB0_FAB1;

    reg [1:0] state;
    reg old_reset;
    reg frame_written_q;
    reg old_frame_strobe;

    assign fsm_state_o = state;
    // Not ready on an fsm_reset edge either: that cycle takes the reset branch and
    // drops write_data, e.g. the first AXI word after the UART hands the bus back.
    assign cfg_ready_o = (state != WAIT_STROBE) && (old_reset == fsm_reset);

    always @(posedge CLK, negedge reset_n) begin : P_FSM
        if (!reset_n) begin
            old_reset              <= 1'b0;
            state                  <= UNSYNCED;
            row_index              <= 5'b00000;
            frame_address_register <= 0;
            frame_strobe           <= 1'b0;
            frame_written_q        <= 1'b0;
            cfg_done_pulse_o       <= 1'b0;
        end else begin
            old_reset        <= fsm_reset;
            frame_strobe     <= 1'b0;
            cfg_done_pulse_o <= 1'b0;

            // Configuration activates only after detecting the 32-bit sync pattern 0xFAB0_FAB1.
            // This allows the same bitfile to be used for UART or parallel config, with arbitrary
            // metadata in the header, provided the header is 4-byte padded.
            if (old_reset != fsm_reset) begin
                state           <= UNSYNCED;
                row_index       <= 5'b00000;
                frame_written_q <= 1'b0;
            end else begin
                case (state)
                    UNSYNCED: begin
                        if (write_strobe == 1'b1) begin
                            if (write_data == SYNC_HEADER_PATTERN) begin
                                state           <= SYNC_HEADER;
                                frame_written_q <= 1'b0;
                            end
                        end
                    end
                    SYNC_HEADER: begin
                        if (write_strobe == 1'b1) begin
                            if (write_data[desync_flag] == 1'b1) begin
                                state           <= UNSYNCED;
                                frame_written_q <= 1'b0;
                                if (frame_written_q) begin
                                    cfg_done_pulse_o <= 1'b1;
                                end
                            end else begin
                                frame_address_register <= write_data;
                                // Deliberate narrowing, silences WIDTHTRUNC
                                row_index <= NumberOfRows[4:0];
                                state     <= WRITE_FRAME_DATA;
                            end
                        end
                    end
                    WRITE_FRAME_DATA: begin
                        if (write_strobe == 1'b1) begin
                            row_index <= row_index - 5'd1;
                            if (row_index == 5'd1) begin
                                frame_strobe    <= 1'b1;
                                frame_written_q <= 1'b1;
                                state           <= WAIT_STROBE;
                            end
                        end
                    end
                    WAIT_STROBE: begin
                        // Hold FrameData and FAR frozen across setup, the 2-cycle
                        // long_frame_strobe pulse, and 1-cycle post-strobe hold.
                        if (!frame_strobe && !old_frame_strobe) begin
                            state <= SYNC_HEADER;
                        end
                    end
                    default: begin
                        state <= UNSYNCED;
                    end
                endcase
            end
        end
    end

    always @(*) begin
        if (write_strobe && cfg_ready_o) begin
            row_select = row_index;
        end else begin
            row_select = {RowSelectWidth{1'b1}};
        end
    end

    always @(posedge CLK, negedge reset_n) begin : P_StrobeREG
        if (!reset_n) begin
            old_frame_strobe  <= 1'b0;
            long_frame_strobe <= 1'b0;
        end else begin
            old_frame_strobe  <= frame_strobe;
            long_frame_strobe <= (frame_strobe || old_frame_strobe);
        end
    end

endmodule
`resetall
